import asyncio
import hashlib
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from test_process import begin, complete
from test_storage import PASSWORD

from fresh_storage.manager import ServerController, create_profile
from fresh_storage.network import classify
from fresh_storage.tui import free_port


@pytest.fixture
def managed(tmp_path, monkeypatch):
    config = tmp_path / "server.json"
    port = free_port()
    create_profile(
        config,
        "Own server",
        tmp_path / "state",
        [tmp_path / "disk"],
        port,
        f"http://127.0.0.1:{port}",
    )
    for name, value in {
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": "9",
        "SMTP_FROM": "test@example.com",
        "SMTP_USER": "test",
        "SMTP_PASSWORD": "unused-test-fixture",
    }.items():
        monkeypatch.setenv(name, value)
    controller = ServerController(config)
    yield controller
    try:
        if controller.runtime():
            controller.stop()
    except (OSError, ValueError, ConnectionError):
        pass
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if controller.snapshot()["state"] == "stopped":
            break
        time.sleep(0.1)


def wait_stopped(controller):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if controller.snapshot()["state"] == "stopped":
            return
        time.sleep(0.1)
    pytest.fail("Managed process did not shut down gracefully")


def test_installed_server_automatically_enrolls_and_rejoins(managed):
    from fresh_storage.membership import AutomaticMesh, EnrollmentAuthority
    from fresh_storage.mesh import MeshNode, create_authority, issue_member

    async def scenario():
        root = managed.config.parent
        authority, entry = root / "operator", root / "entry"
        create_authority(authority)
        issue_member(authority, entry)
        seed = await MeshNode(
            entry / "network.json", enrollment=EnrollmentAuthority(authority)
        ).start()
        directory = root / "directory.json"
        directory.write_text(
            json.dumps(
                {
                    "format": 1,
                    "authority": (authority / "authority.pub").read_text(),
                    "seeds": [{"id": seed.id, "host": "127.0.0.1", "port": seed.port}],
                    "allow_private_peers": True,
                }
            )
        )
        profile = json.loads(managed.config.read_text())
        profile["mesh_network"] = str(directory)
        managed.config.write_text(json.dumps(profile))
        client = await AutomaticMesh(root / "client", directory).start()

        async def online():
            async with asyncio.timeout(25):
                while True:
                    status = await asyncio.to_thread(managed.snapshot)
                    mesh = status.get("mesh") or {}
                    if mesh.get("status") == "connected" and mesh.get("enrollment") == "ready":
                        return mesh
                    await asyncio.sleep(0.1)

        try:
            await asyncio.to_thread(managed.start)
            first = await online()
            async with asyncio.timeout(15):
                while not client.links:
                    await asyncio.sleep(0.1)
            connection, _ = await client.open_owner(first["id"])
            try:
                reader, writer = await connection.open_connection("cloud-storage", 80)
                writer.write(
                    f"GET /health HTTP/1.1\r\nHost: {profile['public_url'].split('://')[1]}\r\nConnection: close\r\n\r\n".encode()
                )
                await writer.drain()
                assert b"200 OK" in await asyncio.wait_for(reader.read(), 10)
                writer.close()
            finally:
                connection.close()
                await connection.wait_closed()
            await asyncio.to_thread(managed.stop)
            await asyncio.to_thread(wait_stopped, managed)
            await asyncio.to_thread(managed.start)
            second = await online()
            assert second["id"] == first["id"]
            assert not (root / "state" / ".server" / "network" / "authority.key").exists()
        finally:
            if managed.runtime():
                await asyncio.to_thread(managed.stop)
                await asyncio.to_thread(wait_stopped, managed)
            await client.close()
            await seed.close()

    asyncio.run(scenario())


def test_background_server_survives_creator_process_exit_and_control_is_private(managed):
    code = "from fresh_storage.manager import ServerController; from pathlib import Path; import sys; ServerController(Path(sys.argv[1])).start()"
    result = subprocess.run(
        [sys.executable, "-c", code, str(managed.config)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert managed.snapshot()["state"] == "running"
    runtime = managed.runtime()
    control = f"http://127.0.0.1:{runtime['port']}"
    assert httpx.get(control + "/status").status_code == 403
    assert httpx.post(control + "/stop").status_code == 403
    assert (
        httpx.post(control + "/stop", headers=[(b"Authorization", b"Bearer \xff")]).status_code
        == 403
    )
    assert (
        httpx.post(control + "/stop", headers={"Authorization": "Bearer wrong"}).status_code == 403
    )
    assert (
        httpx.post(
            control + "/stop",
            headers={
                "Authorization": "Bearer " + runtime["token"],
                "Origin": "http://evil.example",
            },
        ).status_code
        == 403
    )
    settings, _, port, _ = managed.profile()
    assert httpx.get(f"http://127.0.0.1:{port}/status").status_code == 404
    assert httpx.get(f"http://127.0.0.1:{port}/.server/runtime.json").status_code == 404
    assert runtime["token"] not in managed.journal()
    managed.start()  # A second panel must reuse the same background process.
    assert managed.runtime()["pid"] == runtime["pid"]
    managed.stop()
    wait_stopped(managed)
    assert not (settings.directory / ".server" / "runtime.json").exists()


def test_pause_ui_does_not_stop_transfer_and_disabling_account_revokes_access(managed):
    managed.start()
    settings, _, port, _ = managed.profile()
    from test_storage import Mailbox

    from fresh_storage.accounts import Accounts
    from fresh_storage.database import Database, now

    # Seed a verified fixture account directly; production has no HTTP confirmation bypass.
    db = Database(settings.directory / ".server" / "storage.sqlite3")
    accounts = Accounts(db, settings, Mailbox())
    ident = "a" * 32
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO users(id,email,password,verified,created) VALUES(?,?,?,1,?)",
            (ident, "fixture@example.com", accounts.hasher.hash(PASSWORD), now()),
        )
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
        response = client.post(
            "/api/login", json={"email": "fixture@example.com", "password": PASSWORD}
        )
        assert response.status_code == 200
        client.headers["X-CSRF-Token"] = response.json()["csrf"]
        upload = begin(client, "resumable.txt", b"abcdef")
        assert (
            client.put(
                "/api/uploads/" + upload, content=b"abc", headers={"Upload-Offset": "0"}
            ).status_code
            == 200
        )
        # Drop the panel/controller object and reconnect with a new one.
        reopened = ServerController(managed.config)
        assert reopened.snapshot()["transfers"][0]["received"] == 3
        assert (
            client.put(
                "/api/uploads/" + upload, content=b"def", headers={"Upload-Offset": "3"}
            ).status_code
            == 200
        )
        entry = complete(client, upload)
        shared = (
            client.post("/api/files/" + entry + "/shares", json={"hours": 1})
            .json()["url"]
            .split("/s/")[1]
        )
        reopened.user_access(ident, False)
        assert client.get("/api/me").status_code == 401
        assert client.get("/api/public/" + shared).status_code == 404
        reopened.user_access(ident, True)
        assert (
            client.post(
                "/api/login", json={"email": "fixture@example.com", "password": PASSWORD}
            ).status_code
            == 200
        )
        assert client.get("/api/files/" + entry + "/content").content == b"abcdef"


def test_settings_edit_requires_stopped_service_and_port_collision_is_explicit(managed):
    managed.start()
    before = managed.config.read_bytes()
    with pytest.raises(RuntimeError):
        managed.save_access("https://files.example.com", False, 7)
    assert managed.config.read_bytes() == before
    managed.stop()
    wait_stopped(managed)
    managed.save_access("https://files.example.com", False, 7)
    value = json.loads(managed.config.read_text(encoding="utf-8"))
    assert value["public_url"] == "https://files.example.com" and value["signup"] is False
    assert value["quota_bytes"] == 7 * 1024**3
    _, _, port, _ = managed.profile()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
        sock.listen()
        assert managed.snapshot()["state"] == "unmanaged"
        with pytest.raises(RuntimeError, match="Порт занят"):
            managed.start()
        new_port = free_port()
        mail = managed.config.parent / "private-mail.json"
        mail.write_text("{}", encoding="utf-8")
        managed.save_access("https://files.example.com", False, 7, str(mail), new_port)
        settings, _, actual_port, actual_mail = managed.profile()
        assert actual_port == new_port and actual_mail == mail
        assert settings.origin == "https://files.example.com"


def test_network_classification_does_not_claim_verified_public_access():
    assert classify("100.65.1.2", "8.8.8.8")["status"] == "cgnat"
    assert classify("192.168.10.1", "8.8.8.8")["status"] == "double_nat"
    public = classify("8.8.8.8", "8.8.8.8")
    assert public["status"] == "public_address"
    assert "ещё не доказана" in public["detail"]
    assert classify(None, "8.8.8.8")["status"] == "unknown"
    assert classify("bad-address")["status"] == "unknown"
    assert classify(None, None, ["::1", "bad", "fe80::1"])["global_ipv6"] == []


def test_cancelled_checksum_keeps_staging_and_exits_worker(server, monkeypatch):
    from test_storage import account

    app, mailbox, _ = server
    client = account(app, mailbox, "cancel-check@example.com")
    payload = b"checksum cancellation test"
    response = client.post(
        "/api/uploads",
        json={
            "name": "cancel.txt",
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        },
    )
    ident = response.json()["id"]
    assert (
        client.put(
            "/api/uploads/" + ident, content=payload, headers={"Upload-Offset": "0"}
        ).status_code
        == 200
    )
    stage = app.state.files.stage(ident)
    with app.state.db.connect() as db:
        owner = db.execute("SELECT owner FROM uploads WHERE id=?", (ident,)).fetchone()[0]
    original = Path.open
    reading, release, closed = threading.Event(), threading.Event(), threading.Event()

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()
            closed.set()

        def read(self, size):
            reading.set()
            assert release.wait(5)
            return self.stream.read(size)

    def opened(path, *args, **kwargs):
        stream = original(path, *args, **kwargs)
        return Reader(stream) if path == stage and args and args[0] == "rb" else stream

    async def scenario():
        task = asyncio.create_task(app.state.files.complete(owner, ident))
        try:
            assert await asyncio.to_thread(reading.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        assert await asyncio.to_thread(closed.wait, 5)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", opened)
        asyncio.run(scenario())
    assert stage.read_bytes() == payload
    assert not client.get("/api/files").json()["entries"]
    assert client.post("/api/uploads/" + ident + "/complete").status_code == 200
