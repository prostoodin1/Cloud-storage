"""Real shared-account enrollment proof in isolated Linux NAT/CGNAT namespaces.

Fixture mail is private to this test. No production confirmation bypass is added.
"""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import signal
import ssl
import subprocess
import sys
import time
from pathlib import Path

import httpx

from fresh_storage.control import atomic_json
from fresh_storage.network_client import NetworkClient
from fresh_storage.network_hub import Registry, Upstream, create_hub
from fresh_storage.settings import Settings

from .selfhost import DOMAIN, TOOLS, SelfHostFabric

MODULE = "fresh_storage.netlab.enrollment_probe"


class ProbeFabric(SelfHostFabric):
    def start_devices(self, frontend):
        password = secrets.token_urlsafe(24)
        output = self.cli(
            [
                TOOLS / "zrok2",
                "admin",
                "create",
                "account",
                "--",
                "shared@cloud-storage.test",
                password,
            ]
        )
        token = output.splitlines()[-1].strip()
        self.private_values.extend([password, token])
        account_password = "Private lab user " + secrets.token_hex(16)
        self.private_values.append(account_password)
        config = self.hub["folder"] / "enrollment-hub.json"
        atomic_json(
            config,
            {
                "folder": str(self.hub["folder"] / "hub"),
                "token": token,
                "password": account_password,
            },
        )
        self.service("enrollment-hub", [sys.executable, "-m", MODULE, "--hub", config])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if (self.hub["folder"] / "hub" / "descriptor.json").exists():
                break
            time.sleep(0.1)
        else:
            raise TimeoutError("Private enrollment hub did not start")
        descriptor = json.loads((self.hub["folder"] / "hub" / "descriptor.json").read_text())
        gateway = self.hub["folder"] / "gateway.json"
        value = json.loads(gateway.read_text())
        value["hosts"]["api." + DOMAIN] = 8810
        atomic_json(gateway, value)
        self.services["gateway"].terminate()
        self.services["gateway"].wait(5)
        self.service(
            "gateway", [sys.executable, "-m", "fresh_storage.netlab.selfhost_gateway", gateway]
        )
        self.wait_port(443)
        self.selected = [
            next(d for d in self.devices if d["network"] == net) for net in ["home-a", "mobile"]
        ]
        for device in self.selected:
            atomic_json(
                device["folder"] / "enrollment.json",
                {
                    "state": str(device["folder"] / "storage"),
                    "descriptor": descriptor,
                    "ca": str(self.root / "ca.crt"),
                    "password": account_password,
                },
            )
            self.cli(
                [
                    sys.executable,
                    "-m",
                    MODULE,
                    "--device",
                    device["folder"] / "enrollment.json",
                    "--action",
                    "setup",
                ],
                device=device,
            )
            result = json.loads((device["folder"] / "storage" / "setup-proof.json").read_text())
            with (self.root / "hosts").open("a") as stream:
                stream.write(self.hub["ip"] + " " + result["host"] + "\n")
            value["hosts"][result["host"]] = 8080
        atomic_json(gateway, value)
        self.services["gateway"].terminate()
        self.services["gateway"].wait(5)
        self.service(
            "gateway", [sys.executable, "-m", "fresh_storage.netlab.selfhost_gateway", gateway]
        )
        self.wait_port(443)
        for device in self.selected:
            self.service(
                "publisher-" + device["id"],
                [
                    sys.executable,
                    "-m",
                    MODULE,
                    "--device",
                    device["folder"] / "enrollment.json",
                    "--action",
                    "serve",
                ],
                device=device,
            )


def hub(config):
    import uvicorn

    from fresh_storage.accounts import Accounts
    from fresh_storage.database import Database, now

    value = json.loads(config.read_text())
    root = Path(value["folder"])
    registry = Registry(
        root / "network",
        Upstream("http://127.0.0.1:18080", value["token"]),
        "https://api." + DOMAIN,
        DOMAIN,
    )
    settings = Settings(root, public_url="https://api." + DOMAIN)

    class NoMail:
        def send(self, *args):
            raise RuntimeError("Test fixture does not send mail")

    app = create_hub(settings, NoMail(), registry)
    db = Database(root / "accounts.sqlite3")
    accounts = Accounts(db, settings, NoMail())
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO users(id,email,password,verified,created) VALUES(?,?,?,1,?)",
            ("a" * 32, "owner@cloud-storage.test", accounts.hasher.hash(value["password"]), now()),
        )
    atomic_json(
        root / "descriptor.json",
        {"format": 1, "origin": registry.origin, "public_key": registry.public_key},
    )
    uvicorn.run(app, host="127.0.0.1", port=8810, access_log=False, log_level="warning")


def device(config, action):
    value = json.loads(config.read_text())
    state = Path(value["state"])
    context = ssl.create_default_context(cafile=value["ca"])
    network = NetworkClient(state, transport=httpx.HTTPTransport(verify=context))
    if not network.descriptor_path.exists():
        network.configure(value["descriptor"])
    origin = value["descriptor"]["origin"]
    env = dict(os.environ, SSL_CERT_FILE=value["ca"], ZROK2_API_ENDPOINT=origin, NO_PROXY="*")
    if action == "setup":
        result = network.pair(8800)
        with httpx.Client(verify=context, trust_env=False, timeout=30) as client:
            response = client.post(
                origin + "/api/login",
                json={"email": "owner@cloud-storage.test", "password": value["password"]},
            )
            response.raise_for_status()
            client.headers["X-CSRF-Token"] = response.json()["csrf"]
            client.post(
                origin + "/api/network/approve", json={"code": result["user_code"]}
            ).raise_for_status()
        assert network.poll()
        binding = network.binding()
        with network.native_profile() as root:
            proc = subprocess.run(
                [str(TOOLS / "zrok2"), "enable", "--headless", "--", binding["token"]],
                env=env | {"HOME": str(root)},
                capture_output=True,
                timeout=60,
            )
            if proc.returncode:
                raise RuntimeError(
                    "Native scoped enrollment failed: " + proc.stderr.decode()[-1500:]
                )
            saved = json.loads((root / ".zrok2/environment.json").read_text())
            assert saved["zrok_token"] == binding["token"]
        atomic_json(
            state / "setup-proof.json",
            {
                "installation": binding["installation"],
                "host": binding["name"] + "." + DOMAIN,
                "url": binding["url"],
                "environment": saved["ziti_identity"],
                "scoped_token_only": True,
            },
        )
        return
    binding = network.binding()
    if action == "serve":
        import threading

        import uvicorn

        from fresh_storage.app import create_app

        class NoMail:
            def send(self, *args):
                raise RuntimeError("Use common login")

        app = create_app(
            Settings(
                state,
                public_url=binding["url"],
                access_mode="open",
                signup=False,
                minimum_free_bytes=0,
            ),
            NoMail(),
        )
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=8800, access_log=False, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        with network.native_profile() as root:
            log = (state / "publication.log").open("ab", buffering=0)
            proc = subprocess.Popen(
                [
                    str(TOOLS / "zrok2"),
                    "share",
                    "public",
                    "--headless",
                    "--force-local",
                    "-n",
                    "public:" + binding["name"],
                    "http://127.0.0.1:8800",
                ],
                env=env | {"HOME": str(root)},
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            stopping = threading.Event()
            signal.signal(signal.SIGTERM, lambda *_: stopping.set())
            try:
                while proc.poll() is None and not stopping.wait(1):
                    pass
            finally:
                proc.terminate()
                proc.wait(10)
                log.close()
                server.should_exit = True
                thread.join(10)
        if stopping.is_set():
            return
        raise RuntimeError("Publisher exited unexpectedly")
    if action == "exercise":
        target = json.loads(Path(value["target"]).read_text())
        with httpx.Client(verify=context, trust_env=False, timeout=90) as client:
            login = client.post(
                origin + "/api/login",
                json={"email": "owner@cloud-storage.test", "password": value["password"]},
            )
            login.raise_for_status()
            client.headers["X-CSRF-Token"] = login.json()["csrf"]
            result = client.post(
                origin + "/api/network/join", json={"installation": target["installation"]}
            )
            result.raise_for_status()
            import base64

            envelope = json.loads(
                base64.urlsafe_b64decode(result.json()["url"].split("cloud-login=")[1])
            )
            joined = client.post(target["url"] + "/api/network/join", json=envelope)
            joined.raise_for_status()
            client.headers["X-CSRF-Token"] = joined.json()["csrf"]
            data = (b"Cloud Storage shared-account NAT proof\n" * 1024**2)[: 32 * 1024**2]
            digest = hashlib.sha256(data).hexdigest()
            upload = client.post(
                target["url"] + "/api/uploads",
                json={"name": "network-proof.bin", "size": len(data), "sha256": digest},
            )
            upload.raise_for_status()
            ident = upload.json()["id"]
            # Two HTTP connections with a persisted offset simulate interruption/resume.
            for offset in range(0, len(data), 1024**2):
                response = client.put(
                    target["url"] + "/api/uploads/" + ident,
                    content=data[offset : offset + 1024**2],
                    headers={"Upload-Offset": str(offset)},
                )
                response.raise_for_status()
                if offset == 0:
                    routes = json.loads(
                        subprocess.check_output(["ip", "-j", "route", "show", "default"])
                    )
                    subprocess.run(["ip", "link", "set", "eth0", "down"], check=True)
                    try:
                        time.sleep(1)
                    finally:
                        subprocess.run(["ip", "link", "set", "eth0", "up"], check=True)
                        for route in routes:
                            subprocess.run(
                                [
                                    "ip",
                                    "route",
                                    "replace",
                                    "default",
                                    "via",
                                    route["gateway"],
                                    "dev",
                                    route["dev"],
                                ],
                                check=True,
                            )
            complete = client.post(target["url"] + "/api/uploads/" + ident + "/complete")
            complete.raise_for_status()
            entry = complete.json()["entry"]
            downloaded = client.get(target["url"] + "/api/files/" + entry + "/content")
            downloaded.raise_for_status()
            assert hashlib.sha256(downloaded.content).hexdigest() == digest
            atomic_json(
                state / "transfer-proof.json",
                {
                    "bytes": len(data),
                    "sha256": digest,
                    "tls_verified": True,
                    "central_login": True,
                    "upload_and_download": True,
                    "link_outage_between_chunks": True,
                },
            )
        return


async def run(root, report):
    fabric = ProbeFabric(root, 12)
    success = False
    try:
        fabric.build()
        targets = fabric.selected
        # Wait for the real named shares and the real file servers.
        for device_info in targets:
            setup = json.loads((device_info["folder"] / "storage/setup-proof.json").read_text())
            deadline = time.monotonic() + 90
            while True:
                try:
                    text = fabric.cli(
                        [
                            "curl",
                            "--cacert",
                            fabric.root / "ca.crt",
                            "-sf",
                            setup["url"] + "/health",
                        ],
                        device=targets[0],
                        timeout=5,
                    )
                    if text:
                        break
                except RuntimeError:
                    pass
                if time.monotonic() > deadline:
                    raise RuntimeError("Native named share did not become healthy")
                await asyncio.sleep(1)
        # Cross-network clients: first uploads to the CGNAT owner, then reverse.
        for source, target in [(targets[0], targets[1]), (targets[1], targets[0])]:
            config = source["folder"] / "enrollment.json"
            value = json.loads(config.read_text())
            value["target"] = str(target["folder"] / "storage/setup-proof.json")
            atomic_json(config, value)
            # Advertise presence with its signed per-install key from the device namespace.
            fabric.cli(
                [
                    sys.executable,
                    "-c",
                    "import json,ssl,httpx;from pathlib import Path;from fresh_storage.network_client import NetworkClient;v=json.loads(Path(__import__('sys').argv[1]).read_text());c=NetworkClient(v['state'],transport=httpx.HTTPTransport(verify=ssl.create_default_context(cafile=v['ca'])));c.heartbeat('open')",
                    target["folder"] / "enrollment.json",
                ],
                device=target,
            )
            fabric.cli(
                [sys.executable, "-m", MODULE, "--device", config, "--action", "exercise"],
                device=source,
                timeout=240,
            )
        setups = [
            json.loads((d["folder"] / "storage/setup-proof.json").read_text()) for d in targets
        ]
        transfers = [
            json.loads((d["folder"] / "storage/transfer-proof.json").read_text()) for d in targets
        ]
        success = True
        atomic_json(
            report,
            {
                "success": True,
                "physical_internet": False,
                "topology": ["home NAT", "mobile double NAT / CGNAT"],
                "real_native_zrok": "2.0.12",
                "service_accounts": 1,
                "separate_environments": len({s["environment"] for s in setups}),
                "separate_addresses": len({s["url"] for s in setups}),
                "operator_token_distributed": False,
                "transfers": transfers,
            },
        )
    finally:
        await fabric.close_agents()
        if success:
            fabric.cleanup_files()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hub", type=Path)
    parser.add_argument("--device", type=Path)
    parser.add_argument("--action")
    parser.add_argument("--run", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.hub:
        hub(args.hub)
    elif args.device:
        device(args.device, args.action)
    else:
        base = Path("/opt/cloud-storage-network-lab/runs").resolve()
        if not args.run.resolve().is_relative_to(base) or args.run.resolve() == base:
            raise ValueError("Run directory outside laboratory")
        asyncio.run(run(args.run, args.report))


if __name__ == "__main__":
    main()
