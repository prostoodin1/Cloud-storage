"""Air-gapped real zrok2/OpenZiti instance on Network Lab's isolated WAN."""

import argparse
import asyncio
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fresh_storage.control import atomic_json

from .fabric import Fabric, command, emit

TOOLS = Path("/opt/cloud-storage-selfhost-lab/bin")
DOMAIN = "cloud-storage.test"


class SelfHostFabric(Fabric):
    def __init__(self, root, count):
        super().__init__(root, count)
        self.hub = self.devices[0]
        self.hub["name"] = "Наш zrok2 / OpenZiti"
        self.devices[1].update(role="client", name="Клиент виртуального WAN", kind="Linux")
        self.sequence, self.services = 0, {}
        self.ziti_password = secrets.token_urlsafe(32)
        self.admin_token = secrets.token_hex(32)
        self.private_values = [self.ziti_password, self.admin_token, self.secret]

    def stage(self, message, progress):
        self.event(message)
        emit({"type": "progress", "message": message, "progress": progress})

    def invocation(self, device, args):
        return [
            "ip",
            "netns",
            "exec",
            device["id"],
            "unshare",
            "-m",
            "--propagation",
            "private",
            sys.executable,
            "-m",
            "fresh_storage.netlab.device_exec",
            str(device["folder"]),
            *map(str, args),
        ]

    def environment(self, extra=None):
        value = dict(os.environ)
        value.update(
            PATH=str(TOOLS) + ":/usr/sbin:/usr/bin:/sbin:/bin",
            ZROK2_API_ENDPOINT="http://127.0.0.1:18080",
            ZROK2_ADMIN_TOKEN=self.admin_token,
            NO_PROXY="*",
            GODEBUG="netdns=go",
        )
        value.update(extra or {})
        return value

    def certificates(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Cloud Storage isolated lab CA")])
        now = datetime.now(UTC)
        ca = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .sign(key, hashes.SHA256())
        )
        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        leaf = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "*." + DOMAIN)]))
            .issuer_name(name)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName("*." + DOMAIN)]), critical=False
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256())
        )
        (self.root / "ca.crt").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
        hub = self.hub["folder"]
        (hub / "gateway.crt").write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
        (hub / "gateway.key").write_bytes(
            leaf_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        (hub / "gateway.key").chmod(0o600)
        atomic_json(
            hub / "gateway.json",
            {
                "cert": str(hub / "gateway.crt"),
                "key": str(hub / "gateway.key"),
                "hosts": {"api." + DOMAIN: 18080, "files." + DOMAIN: 8080},
            },
        )

    def cli(self, args, device=None, timeout=60, extra=None):
        device = device or self.hub
        self.sequence += 1
        try:
            result = subprocess.run(
                self.invocation(device, args),
                env=self.environment(extra),
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=self.root,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Self-hosted step {self.sequence} timed out") from None
        output = result.stdout + result.stderr
        path = self.root / f"bootstrap-{self.sequence:03d}.log"
        path.write_text(output)
        path.chmod(0o600)
        if result.returncode:
            safe = output[-900:]
            for value in self.private_values:
                safe = safe.replace(value, "[secret]")
            raise RuntimeError(f"Self-hosted step {self.sequence} failed: {safe}")
        return result.stdout.strip()

    def service(self, name, args, extra=None, device=None):
        log = (self.root / (name + ".log")).open("ab", buffering=0)
        self.logs.append(log)
        process = subprocess.Popen(
            self.invocation(device or self.hub, args),
            env=self.environment(extra),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=self.root,
        )
        self.processes["service-" + name] = process
        self.services[name] = process
        return process

    def wait_port(self, port, timeout=90):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                with socket.create_connection((self.hub["ip"], port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.5)
        raise TimeoutError(f"Self-hosted service port {port} did not start")

    def wait_api(self, timeout=90):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                output=self.cli(["curl", "-sf", "-H", "Accept: application/zrok.v1+json", "http://127.0.0.1:18080/api/v2/versions"], timeout=3)
                if json.loads(output).get("controllerVersion"):
                    return
            except (RuntimeError, subprocess.TimeoutExpired):
                time.sleep(0.5)
        raise TimeoutError("Our zrok API did not start")

    def controller_config(self, dynamic=False):
        hub = self.hub["folder"]
        dynamic_block = (
            (
                f"dynamic_proxy_controller:\n  identity_path: {hub}/home/.zrok2/identities/dynamicProxyController.json\n"
                "  service_name: dynamicProxyController\n  amqp_publisher:\n"
                "    url: amqp://guest:guest@127.0.0.1:5672\n    exchange_name: dynamicProxy\n"
            )
            if dynamic
            else ""
        )
        config = (
            f"v: 4\nadmin:\n  secrets: [{json.dumps(self.admin_token)}]\n"
            + dynamic_block
            + "endpoint:\n  host: 127.0.0.1\n  port: 18080\n"
            f"store:\n  type: sqlite3\n  path: {hub}/zrok.sqlite3\n"
            f"ziti:\n  api_endpoint: https://ziti.{DOMAIN}:1280\n  username: admin\n  password: {json.dumps(self.ziti_password)}\n"
            "invites:\n  invites_open: false\nlimits:\n  enforcing: false\n"
            "  environments: -1\n  shares: -1\n  reserved_shares: -1\n  unique_names: -1\n  share_frontends: -1\n"
        )
        path = hub / "controller.yaml"
        path.write_text(config)
        path.chmod(0o600)
        return path

    def build(self):
        super().build(network_only=True)
        for device in self.devices:
            atomic_json(
                device["folder"] / "agent.json", {k: v for k, v in device.items() if k != "folder"}
            )
        # A private /etc/hosts bind per device, never the WSL or Windows hosts file.
        (self.root / "hosts").write_text(
            "127.0.0.1 localhost\n::1 localhost\n"
            + self.hub["ip"]
            + f" api.{DOMAIN} ziti.{DOMAIN} router.{DOMAIN} files.{DOMAIN}\n"
        )
        # zrok needs its controller and router, rather than the SSH lab's 2222.
        command(
            "iptables",
            "-A",
            "FORWARD",
            "-i",
            "lan",
            "-o",
            "wan",
            "-p",
            "tcp",
            "-m",
            "multiport",
            "--dports",
            "443,1280,3022",
            "-j",
            "ACCEPT",
            namespace="router-office",
        )
        self.stage("Запускаю наш OpenZiti: контроллер и маршрутизатор", 0.15)
        hub = self.hub["folder"]
        self.service(
            "ziti",
            [
                TOOLS / "ziti",
                "edge",
                "quickstart",
                "--home",
                hub / "ziti",
                "--ctrl-address",
                "ziti." + DOMAIN,
                "--router-address",
                "router." + DOMAIN,
                "--ctrl-port",
                "1280",
                "--router-port",
                "3022",
                "--username",
                "admin",
                "--password",
                self.ziti_password,
                "--trust-domain",
                DOMAIN,
            ],
        )
        self.wait_port(1280)
        self.wait_port(3022)
        self.cli(
            [
                TOOLS / "ziti",
                "edge",
                "login",
                "https://ziti." + DOMAIN + ":1280",
                "-u",
                "admin",
                "-p",
                self.ziti_password,
                "-y",
            ]
        )
        self.stage("Запускаю нашу очередь RabbitMQ", 0.25)
        for folder in ["rabbit-db", "rabbit-log"]:
            (hub / folder).mkdir()
        self.service(
            "rabbitmq",
            ["rabbitmq-server"],
            extra={
                "RABBITMQ_NODENAME": "cloudstorage@localhost",
                "RABBITMQ_MNESIA_BASE": "/var/lib/rabbitmq/db",
                "RABBITMQ_LOG_BASE": "/var/lib/rabbitmq/log",
                "RABBITMQ_PID_FILE": "/var/lib/rabbitmq/rabbit.pid",
                "RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS": "+S 2:2 +A 4",
            },
        )
        # RabbitMQ is intentionally loopback-only: test from its own namespace.
        end = time.monotonic() + 90
        while True:
            try:
                self.cli(
                    [
                        sys.executable,
                        "-c",
                        "import socket; socket.create_connection(('127.0.0.1',5672),1).close()",
                    ],
                    timeout=3,
                )
                break
            except (RuntimeError, subprocess.TimeoutExpired):
                if time.monotonic() > end:
                    raise TimeoutError("Private RabbitMQ did not start") from None
                time.sleep(0.5)
        self.stage("Создаю собственный zrok2 без тарифного лимита", 0.35)
        config = self.controller_config()
        self.cli([TOOLS / "zrok2", "admin", "bootstrap", config], timeout=120)
        self.service("controller", [TOOLS / "zrok2", "controller", config])
        self.wait_api()
        identities = json.loads(
            self.cli([TOOLS / "ziti", "edge", "list", "identities", 'name="public"', "-j"])
        )
        public_id = identities["data"][0]["id"]
        output = self.cli(
            [TOOLS / "zrok2", "admin", "create", "frontend", "--dynamic", "--", public_id, "public"]
        )
        match = re.search(r"frontend ['\"]([A-Za-z0-9]+)['\"]", output)
        if not match:
            raise RuntimeError("Our frontend token was not returned")
        frontend = match.group(1)
        self.cli(
            [TOOLS / "zrok2", "admin", "create", "namespace", "--token", "public", "--open", DOMAIN]
        )
        self.cli(
            [
                TOOLS / "zrok2",
                "admin",
                "create",
                "namespace-frontend",
                "public",
                frontend,
                "--default",
            ]
        )
        self.cli([TOOLS / "zrok2", "admin", "create", "identity", "dynamicProxyController"])
        identities = json.loads(
            self.cli(
                [
                    TOOLS / "ziti",
                    "edge",
                    "list",
                    "identities",
                    'name="dynamicProxyController"',
                    "-j",
                ]
            )
        )
        zid = identities["data"][0]["id"]
        self.cli([TOOLS / "ziti", "edge", "create", "service", "dynamicProxyController"])
        self.cli(
            [
                TOOLS / "ziti",
                "edge",
                "create",
                "serp",
                "dpc-serp",
                "--edge-router-roles",
                "#all",
                "--service-roles",
                "@dynamicProxyController",
            ]
        )
        self.cli(
            [
                TOOLS / "ziti",
                "edge",
                "create",
                "sp",
                "dpc-bind",
                "Bind",
                "--identity-roles",
                "@" + zid,
                "--service-roles",
                "@dynamicProxyController",
            ]
        )
        self.cli(
            [
                TOOLS / "ziti",
                "edge",
                "create",
                "sp",
                "dpc-dial",
                "Dial",
                "--identity-roles",
                "@public",
                "--service-roles",
                "@dynamicProxyController",
            ]
        )
        self.services["controller"].terminate()
        self.services["controller"].wait(timeout=15)
        self.controller_config(dynamic=True)
        self.service("controller", [TOOLS / "zrok2", "controller", config])
        self.wait_api()
        frontend_config = hub / "frontend.yaml"
        frontend_config.write_text(
            f"v: 1\nfrontend_token: {frontend}\nidentity: public\nbind_address: 127.0.0.1:8080\nhost_match: {DOMAIN}\n"
            "mapping_refresh_interval: 1m\namqp_subscriber:\n  url: amqp://guest:guest@127.0.0.1:5672\n"
            "  exchange_name: dynamicProxy\ncontroller:\n"
            f"  identity_path: {hub}/home/.zrok2/identities/public.json\n  service_name: dynamicProxyController\n"
        )
        self.stage("Проверяю наш динамический шлюз", 0.6)
        # DPC must have a bound terminator before the frontend starts.
        for _ in range(60):
            data = json.loads(
                self.cli(
                    [
                        TOOLS / "ziti",
                        "edge",
                        "list",
                        "terminators",
                        'service.name="dynamicProxyController"',
                        "-j",
                    ]
                )
            )
            if data["data"]:
                break
            time.sleep(0.5)
        else:
            raise TimeoutError("Our dynamic proxy controller did not bind")
        self.service("frontend", [TOOLS / "zrok2", "access", "dynamicProxy", frontend_config])
        self.stage("Собственные контроллер, маршрутизатор и шлюз запущены", 0.7)
        self.certificates()
        self.service(
            "gateway",
            [sys.executable, "-m", "fresh_storage.netlab.selfhost_gateway", hub / "gateway.json"],
        )
        self.wait_port(443)
        self.start_devices(frontend)

    def start_devices(self, frontend):
        self.stage("Подключаю независимые установки к нашему API", 0.8)
        (self.root / "commands").mkdir(exist_ok=True)
        for device in self.devices:
            value = {k: v for k, v in device.items() if k != "folder"}
            value.update(
                transport="self-hosted zrok2",
                api="https://api." + DOMAIN,
                public_url="https://files." + DOMAIN,
                ca=str(self.root / "ca.crt"),
                hub_id=self.hub["mesh_id"],
                hub_ip=self.hub["ip"],
            )
            if device["role"] != "relay":
                password = "-" + secrets.token_urlsafe(24)
                self.private_values.append(password)
                output = self.cli(
                    [
                        TOOLS / "zrok2",
                        "admin",
                        "create",
                        "account",
                        "--",
                        device["id"] + "@selfhost.test",
                        password,
                    ]
                )
                token = output.splitlines()[-1].strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]+", token):
                    raise RuntimeError("Our zrok did not issue an environment enrollment token")
                self.private_values.append(token)
                value["enable_token"] = token
            if device["role"] == "owner":
                value["password"] = self.secret
            atomic_json(device["folder"] / "agent.json", value)
            self.service(
                "agent-" + device["id"],
                [
                    sys.executable,
                    "-W",
                    "ignore",
                    "-u",
                    "-m",
                    "fresh_storage.netlab.selfhost_agent",
                    device["folder"],
                ],
                extra={"ZROK2_API_ENDPOINT": value["api"], "SSL_CERT_FILE": value["ca"]},
                device=device,
            )
            self.processes[device["id"]] = self.services["agent-" + device["id"]]
        atomic_json(
            self.root / "selfhost-ready.json",
            {
                "domain": DOMAIN,
                "hub": self.hub["ip"],
                "frontend": frontend,
                "api": "http://127.0.0.1:18080",
                "limits_enforcing": False,
                "physical_internet": False,
                "services": {name: p.pid for name, p in self.services.items()},
            },
        )

    def snapshot(self):
        value = super().snapshot()
        value.update(
            transport="selfhost-zrok",
            selfhost={
                "api": "https://api." + DOMAIN,
                "public_url": "https://files." + DOMAIN,
                "hosted_service": False,
                "limits_enforcing": False,
                "isolation": getattr(self, "isolation_proof", {}),
                "services": {
                    name: p.poll() is None
                    for name, p in self.services.items()
                    if not name.startswith("agent-")
                },
            },
        )
        return value

    async def run(self):
        try:
            self.build()
            routes = json.loads(command("ip", "-j", "route", capture=True))
            self.isolation_proof = {
                "wan_interfaces": [
                    x["ifname"] for x in json.loads(command("ip", "-j", "address", capture=True))
                ],
                "wan_routes": routes,
                "no_default_route": not any(r.get("dst") == "default" for r in routes),
            }
            emit({"type": "selfhost-ready", "run": str(self.root)})
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            queue = asyncio.Queue()

            def read_input():
                for line in sys.stdin:
                    try:
                        value = json.loads(line)
                        loop.call_soon_threadsafe(queue.put_nowait, value)
                    except ValueError:
                        continue
                loop.call_soon_threadsafe(queue.put_nowait, {"action": "stop"})

            import threading

            threading.Thread(target=read_input, daemon=True).start()
            for sig in [signal.SIGINT, signal.SIGTERM]:
                loop.add_signal_handler(sig, stop.set)
            while (
                not self.stopping
                and not stop.is_set()
                and not (self.root / "stop.json").exists()
                and time.time() - self.created < 6 * 3600
            ):
                emit(self.snapshot())
                try:
                    value = await asyncio.wait_for(queue.get(), 0.3)
                    atomic_json(self.root / "commands" / (secrets.token_hex(8) + ".json"), value)
                except TimeoutError:
                    pass
                for path in sorted((self.root / "commands").glob("*.json")):
                    value = json.loads(path.read_text())
                    path.unlink()
                    if value.get("action") == "restart-gateway":
                        old = self.services["gateway"]
                        old.terminate()
                        await asyncio.to_thread(old.wait, 5)
                        self.service(
                            "gateway",
                            [
                                sys.executable,
                                "-m",
                                "fresh_storage.netlab.selfhost_gateway",
                                self.hub["folder"] / "gateway.json",
                            ],
                        )
                    else:
                        await self.handle(value)
                try:
                    await asyncio.wait_for(stop.wait(), 0.5)
                except TimeoutError:
                    pass
        finally:
            await self.close_agents()
        self.cleanup_files()
        emit(
            {
                "type": "stopped",
                "message": "Свой zrok остановлен; приватные сети и учётные данные стенда удалены",
            }
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--devices", type=int, default=12)
    args = parser.parse_args()
    base = Path("/opt/cloud-storage-network-lab/runs")
    if not args.run.resolve().is_relative_to(base) or args.run.resolve() == base:
        raise ValueError("Self-hosted run outside Network Lab")
    asyncio.run(SelfHostFabric(args.run, args.devices).run())


if __name__ == "__main__":
    main()
