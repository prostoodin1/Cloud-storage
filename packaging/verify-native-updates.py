"""Private end-to-end update proof using genuine frozen Windows processes."""

import hashlib
import ipaddress
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

sys.path.insert(0, str(Path("tests").resolve()))
from test_storage import Mailbox, account, upload

from fresh_storage.app import create_app
from fresh_storage.control import atomic_json
from fresh_storage.deployment import executable, package_name, read_pointer
from fresh_storage.manager import ServerController, create_profile
from fresh_storage.update_install import Service, UpdateInstaller
from fresh_storage.update_release import create_key, sign_release
from fresh_storage.updates import SecureRedirect, UpdateClient, UpdateError

root = Path(".mesh-lab").resolve() / ("native-updates-" + uuid.uuid4().hex)
root.mkdir()
releases = root / "releases"
releases.mkdir()
canary_data = json.loads(Path(".mesh-lab/update-canaries.json").read_text())
canaries = canary_data["versions"]
baseline_version = canary_data.get("baseline", "0.9.2")
good_version = next(version for version, item in canaries.items() if not item["broken"])
broken_version = next(version for version, item in canaries.items() if item["broken"])
baseline = Path("dist/CloudStorage").resolve()
environment = {
    key: os.environ.get(key)
    for key in ["SMTP_HOST", "SMTP_PORT", "SMTP_FROM", "SMTP_USER", "SMTP_PASSWORD"]
}
os.environ.update(
    SMTP_HOST="127.0.0.1",
    SMTP_PORT="9",
    SMTP_FROM="test@example.com",
    SMTP_USER="test",
    SMTP_PASSWORD="fixture-unused",
)
proof = {
    "kind": "private frozen Windows update builds; not public releases",
    "root": str(root),
    "instances": [],
}
proof["driver_pid"] = os.getpid()
proof["success"] = False
Path(".mesh-lab/native-update-proof.json").write_text(json.dumps(proof, indent=2))
print("Preparing actual HTTPS packages at " + str(root), flush=True)
services, clients = [], []


def certs():
    now = datetime.now(UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Private Update Test CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, True, True, None, None), True
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), False)
        .sign(key, hashes.SHA256())
    )
    server_key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")]))
        .issuer_name(name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, False, False, None, None), True
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()), False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), False)
        .sign(key, hashes.SHA256())
    )
    (root / "ca.crt").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (root / "server.crt").write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    (root / "server.key").write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(root / "server.crt", root / "server.key")
    return server_context, ssl.create_default_context(cafile=str(root / "ca.crt"))


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(releases), **kwargs)

    def log_message(self, *_):
        pass


server_context, client_context = certs()
server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
server.socket = server_context.wrap_socket(server.socket, server_side=True)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
url = f"https://127.0.0.1:{server.server_port}"
signing = root / "private.update-key.pem"
public = create_key(signing)
for version in [good_version, broken_version]:
    bundle = Path(canaries[version]["bundle"])
    archive = releases / package_name(version)
    with zipfile.ZipFile(
        archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
    ) as outgoing:
        for path in sorted(bundle.rglob("*")):
            if path.is_file():
                outgoing.write(path, path.relative_to(bundle).as_posix())
        for path in (baseline / "components").glob("*"):
            outgoing.write(path, "components/" + path.name)
    sign_release(signing, version, url, [archive], releases / f"manifest-{version}.json")
    print("Signed private test package " + version, flush=True)


class AuditedService(Service):
    def __init__(self, controller, origin):
        super().__init__(controller)
        self.origin, self.probes = origin, []

    def start(self, program, version, *, probe=True):
        super().start(program, version, probe=probe)
        if probe:
            response = httpx.get(self.origin + "/api/files", timeout=5)
            assert response.status_code == 503
            self.probes.append({"version": version, "customer_http_during_probe": 503})


try:
    records = []
    for index in range(2):
        print("Checking separate installation " + str(index + 1), flush=True)
        folder = root / f"instance-{index + 1}"
        program = folder / "program"
        shutil.copytree(
            baseline,
            program,
            ignore=lambda src, names: ["components"] if Path(src) == baseline else [],
        )
        old = program / "versions" / baseline_version
        shutil.copytree(
            baseline,
            old,
            ignore=lambda src, names, copy_index=index: (
                ["components"] if copy_index == 1 and Path(src) == baseline else []
            ),
        )
        atomic_json(program / ".installation.json", {"format": 1, "product": "cloud-storage-fresh"})
        atomic_json(program / "current.json", {"format": 1, "version": baseline_version})
        config, state, files = (
            folder / "profile/server.json",
            folder / "state",
            folder / "owner-disk",
        )
        with socket.socket() as port_probe:
            port_probe.bind(("127.0.0.1", 0))
            port = port_probe.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        create_profile(config, "Native " + str(index + 1), state, [files], port, origin)
        controller = ServerController(config)
        settings = controller.profile()[0]
        mail = Mailbox()
        fixture_app = create_app(settings, mail)
        alice = account(fixture_app, mail, f"owner{index + 1}@example.com")
        content = os.urandom(128 * 1024)
        entry, _ = upload(alice, content, "keep-native.txt")
        client = httpx.Client(
            base_url=origin,
            cookies=dict(alice.cookies),
            headers={"X-CSRF-Token": alice.headers["X-CSRF-Token"], "Origin": origin},
            timeout=30,
        )
        clients.append(client)
        zrok = state / ".server/zrok2/profiles/test/.zrok2/environment.json"
        zrok.parent.mkdir(parents=True)
        zrok.write_text('{"fixture_identity":"native-instance-' + str(index) + '"}')
        original_config = config.read_bytes()
        original_id = (state / ".server/instance.id").read_bytes()
        original_zrok = zrok.read_bytes()
        initial = Service(controller)
        services.append(initial)
        initial.start(executable(program, baseline_version), baseline_version, probe=False)
        assert client.get("/api/files/" + entry + "/content").content == content
        source = {"manifest_url": url + f"/manifest-{good_version}.json", "public_key": public}
        atomic_json(config.parent / "update-source.json", source)
        updater = UpdateClient.from_config(config)
        updater.current = baseline_version
        assert updater.allow_local_http is False
        updater.opener = urllib.request.build_opener(
            SecureRedirect(), urllib.request.HTTPSHandler(context=client_context)
        )
        release = updater.check()
        downloaded = updater.download(release, lambda *_: None)
        audited = AuditedService(controller, origin)
        services.append(audited)
        installer = UpdateInstaller(controller, program, updater, service=audited)
        phases = []
        pending_data = os.urandom(256 * 1024)
        response = client.post(
            "/api/uploads",
            json={
                "name": "resume-native.bin",
                "size": len(pending_data),
                "sha256": hashlib.sha256(pending_data).hexdigest(),
            },
        )
        assert response.status_code == 200, response.text
        pending = response.json()["id"]
        offset = 64 * 1024
        assert (
            client.put(
                "/api/uploads/" + pending,
                content=pending_data[:offset],
                headers={"Upload-Offset": "0"},
            ).status_code
            == 200
        )
        if index == 0:
            entered, allow = threading.Event(), threading.Event()
            second = pending_data[offset : offset * 2]

            def slow_body(data=second, started=entered, permission=allow):
                yield data[:16384]
                started.set()
                assert permission.wait(30)
                yield data[16384:]

            with ThreadPoolExecutor(max_workers=2) as pool:
                transfer = pool.submit(
                    client.put,
                    "/api/uploads/" + pending,
                    content=slow_body(),
                    headers={"Upload-Offset": str(offset), "Content-Length": str(len(second))},
                )
                assert entered.wait(5)
                future = pool.submit(installer.apply, release, downloaded, phases.append)
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    status = controller.request("/status")
                    if status["update_gate"]["paused"]:
                        assert status["update_gate"]["active_requests"] >= 1
                        assert client.get("/api/files").status_code == 503
                        break
                    time.sleep(0.05)
                else:
                    raise AssertionError("Did not observe actual draining request")
                allow.set()
                assert transfer.result(15).status_code == 200
                future.result(180)
            offset *= 2
        else:
            installer.apply(release, downloaded, phases.append)
        assert read_pointer(program) == good_version
        launched = subprocess.run(
            [str(program / "CloudStorage.exe"), "--version"],
            capture_output=True,
            check=True,
            timeout=30,
        )
        assert launched.stdout.decode().strip().split()[-1] == good_version
        interface = subprocess.run(
            [str(program / "CloudStorage.exe"), "--check-interface"],
            capture_output=True,
            check=True,
            timeout=30,
        )
        assert json.loads(interface.stdout)["interface"] == "ok"
        assert controller.request("/status")["version"] == good_version
        assert client.get("/api/files/" + entry + "/content").content == content
        response = client.put(
            "/api/uploads/" + pending,
            content=pending_data[offset:],
            headers={"Upload-Offset": str(offset)},
        )
        assert response.status_code == 200, response.text
        completed = client.post("/api/uploads/" + pending + "/complete")
        assert completed.status_code == 200, completed.text
        resumed_entry = completed.json()["entry"]
        assert client.get("/api/files/" + resumed_entry + "/content").content == pending_data
        assert config.read_bytes() == original_config
        assert (state / ".server/instance.id").read_bytes() == original_id
        assert zrok.read_bytes() == original_zrok
        assert (program / "versions" / good_version / "components").is_dir() == (index == 0)
        record = {
            "instance": index + 1,
            "from": baseline_version,
            "to": good_version,
            "https_manifest_and_package_verified": True,
            "preserved_config_identity_zrok": True,
            "download_sha256": hashlib.sha256(content).hexdigest(),
            "resumed_upload_sha256": hashlib.sha256(pending_data).hexdigest(),
            "phases": phases,
            "probes": audited.probes,
            "component_choice_preserved": True,
            "frozen_interface_and_stable_launcher_verified": True,
            "drained_live_upload": index == 0,
        }
        if index == 0:
            updater.url = url + f"/manifest-{broken_version}.json"
            updater.current = good_version
            broken = updater.check()
            bad_download = updater.download(broken, lambda *_: None)
            try:
                installer.apply(broken, bad_download, phases.append)
            except UpdateError as error:
                assert "восстановлена" in str(error), str(error)
            else:
                raise AssertionError("Deliberately broken build was accepted")
            assert read_pointer(program) == good_version
            assert controller.request("/status")["version"] == good_version
            assert client.get("/api/files/" + entry + "/content").content == content
            assert client.get("/api/files/" + resumed_entry + "/content").content == pending_data
            assert config.read_bytes() == original_config
            assert (state / ".server/instance.id").read_bytes() == original_id
            assert zrok.read_bytes() == original_zrok
            record["broken_test_rollback_preserved_session_and_files"] = True
        proof["instances"].append(record)
        records.append((client, entry))
        Path(".mesh-lab/native-update-proof.json").write_text(json.dumps(proof, indent=2))
    assert records[1][0].get("/api/files/" + records[0][1] + "/content").status_code == 404
    proof["cross_installation_isolation"] = True
    proof["success"] = True
finally:
    for service in reversed(services):
        try:
            if service.status():
                service.stop()
        except Exception:
            pass
        if service.owned and service.owned.poll() is None:
            service.owned.terminate()
            service.owned.wait(10)
    for client in clients:
        client.close()
    server.shutdown()
    server.server_close()
    thread.join(3)
    for key, value in environment.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    Path(".mesh-lab/native-update-proof.json").write_text(json.dumps(proof, indent=2))
print(json.dumps(proof))
