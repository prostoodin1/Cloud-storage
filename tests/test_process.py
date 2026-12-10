import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from test_storage import PASSWORD


class ProcessServer:
    def __init__(self, root):
        self.root = root
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.process = None

    def launch(self):
        self.log = (self.root.parent / f"process-{self.port}.log").open("ab")
        self.process = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).with_name("serve_fixture.py")),
                "--directory",
                str(self.root),
                "--port",
                str(self.port),
                *(["--config", str(self.profile)] if getattr(self, "profile", None) else []),
            ],
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )

    def start(self):
        self.launch()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            assert self.process.poll() is None, "Fixture exited; inspect isolated process log"
            try:
                if httpx.get(self.origin + "/health", timeout=1).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.05)
        raise AssertionError("Fixture startup timed out")

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)
        if hasattr(self, "log"):
            self.log.close()

    def account(self, email):
        client = httpx.Client(base_url=self.origin, timeout=30)
        assert client.post("/api/register", json={"email": email}).status_code == 200
        link = json.loads((self.root.parent / "mailbox.json").read_text(encoding="utf-8"))["link"]
        token = urlsplit(link).fragment.split("=", 1)[1]
        response = client.post("/api/verify", json={"token": token, "password": PASSWORD})
        assert response.status_code == 200, response.text
        client.headers["X-CSRF-Token"] = response.json()["csrf"]
        return client


def begin(client, name, data):
    response = client.post(
        "/api/uploads",
        json={"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()},
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def complete(client, ident):
    response = client.post("/api/uploads/" + ident + "/complete")
    assert response.status_code == 200, response.text
    return response.json()["entry"]


def test_real_process_kill_restart_network_loss_parallelism_and_backup(tmp_path):
    server = ProcessServer(tmp_path / "storage")
    clients = []
    try:
        server.start()
        alice = server.account("alice@example.com")
        bob = server.account("bob@example.com")
        clients.extend([alice, bob])
        # A second process may not recover or mutate active storage.
        second = ProcessServer(server.root)
        try:
            second.launch()
            assert second.process.wait(timeout=10) != 0
            assert alice.get("/health").status_code == 200
        finally:
            second.stop()

        data = os.urandom(2 * 1024**2)
        ident = begin(alice, "interrupted.bin", data)
        csrf = alice.headers["X-CSRF-Token"]
        cookie = "; ".join(f"{key}={value}" for key, value in alice.cookies.items())
        sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
        head = (
            f"PUT /api/uploads/{ident} HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\nCookie: {cookie}\r\nX-CSRF-Token: {csrf}\r\nUpload-Offset: 0\r\nContent-Length: {len(data)}\r\n\r\n"
        ).encode()
        sock.sendall(head + data[:65536])
        sock.close()  # A real TCP disconnect halfway through the declared body.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with sqlite3.connect(server.root / ".server" / "storage.sqlite3") as db:
                received = db.execute(
                    "SELECT received FROM uploads WHERE id=?", (ident,)
                ).fetchone()[0]
            stage = server.root / "staging" / ident
            if received == 0 and stage.stat().st_size == 0:
                break
            time.sleep(0.05)
        assert received == 0 and stage.stat().st_size == 0
        assert (
            alice.put(
                "/api/uploads/" + ident, content=data[:1048576], headers={"Upload-Offset": "0"}
            ).status_code
            == 200
        )
        server.stop()  # Abrupt TerminateProcess, no graceful shutdown callback.
        server.start()
        assert alice.get("/api/me").status_code == 200
        assert alice.get("/api/uploads/" + ident).json()["received"] == 1048576
        assert (
            alice.put(
                "/api/uploads/" + ident,
                content=data[1048576:],
                headers={"Upload-Offset": "1048576"},
            ).status_code
            == 200
        )
        entry = complete(alice, ident)
        assert alice.get("/api/files/" + entry + "/content").content == data

        # Chunked requests cannot bypass the 8 MiB limit by omitting Content-Length.
        oversized = begin(alice, "oversized-request.bin", b"x" * (9 * 1024**2))
        response = alice.put(
            "/api/uploads/" + oversized,
            content=(b"x" * 1024**2 for _ in range(9)),
            headers={"Upload-Offset": "0"},
        )
        assert response.status_code == 413, response.text
        assert alice.get("/api/uploads/" + oversized).json()["received"] == 0
        assert (server.root / "staging" / oversized).stat().st_size == 0
        assert alice.delete("/api/uploads/" + oversized).status_code == 200

        # Concurrent conflicting writes: exactly one chunk can win the same offset.
        collision = begin(alice, "collision.bin", b"abcdef")

        def append_once(_):
            return alice.put(
                "/api/uploads/" + collision, content=b"abc", headers={"Upload-Offset": "0"}
            ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(append_once, range(2))) == [200, 409]
        assert (
            alice.put(
                "/api/uploads/" + collision, content=b"def", headers={"Upload-Offset": "3"}
            ).status_code
            == 200
        )
        complete(alice, collision)

        # Mixed users upload simultaneously, while health and metadata stay available.
        def transfer(index):
            client = alice if index % 2 == 0 else bob
            payload = bytes([index]) * 1024**2
            upload_id = begin(client, f"parallel-{index}.bin", payload)
            assert (
                client.put(
                    "/api/uploads/" + upload_id, content=payload, headers={"Upload-Offset": "0"}
                ).status_code
                == 200
            )
            result = complete(client, upload_id)
            assert client.get("/api/files/" + result + "/content").content == payload
            return result

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(transfer, index) for index in range(18)]
            for _ in range(10):
                started = time.monotonic()
                assert alice.get("/health").status_code == 200
                assert time.monotonic() - started < 5
            entries = [future.result(timeout=30) for future in futures]
        for index, result in enumerate(entries):
            stranger = bob if index % 2 == 0 else alice
            assert stranger.get("/api/files/" + result + "/content").status_code == 404

        # Download interruption followed by Range must recreate the same file.
        with alice.stream("GET", "/api/files/" + entry + "/content") as stream:
            first = next(stream.iter_bytes(chunk_size=65536))
        tail = alice.get(
            "/api/files/" + entry + "/content", headers={"Range": f"bytes={len(first)}-"}
        )
        assert tail.status_code == 206 and first + tail.content == data
        share = alice.post("/api/files/" + entry + "/shares", json={"hours": 24}).json()["url"]
        server.stop()
        backup = tmp_path / "backup"
        shutil.copytree(server.root, backup)
        # A restored full-directory backup preserves sessions, file bytes and share key.
        restored = ProcessServer(backup)
        try:
            restored.start()
            restored_client = httpx.Client(
                base_url=restored.origin, cookies=alice.cookies, timeout=15
            )
            clients.append(restored_client)
            assert restored_client.get("/api/me").status_code == 200
            assert restored_client.get("/api/files/" + entry + "/content").content == data
            token = share.split("/s/")[1]
            assert httpx.get(restored.origin + "/api/public/" + token + "/content").content == data
            with sqlite3.connect(backup / ".server" / "storage.sqlite3") as db:
                assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                assert not db.execute("PRAGMA foreign_key_check").fetchall()
        finally:
            restored.stop()
    finally:
        server.stop()
        for client in clients:
            client.close()


def test_one_gib_file_streams_without_one_gib_of_server_memory(tmp_path):
    if shutil.disk_usage(tmp_path).free < 2 * 1024**3:
        pytest.skip("The 1 GiB transfer needs 2 GiB of free test disk space")
    server = ProcessServer(tmp_path / "large-storage")
    client = None
    try:
        server.start()
        client = server.account("large@example.com")
        block = bytes(range(256)) * 32768  # Exactly 8 MiB, reused rather than buffering 1 GiB.
        digest = hashlib.sha256()
        for _ in range(128):
            digest.update(block)
        expected = digest.hexdigest()
        response = client.post(
            "/api/uploads", json={"name": "one-gib.bin", "size": 1024**3, "sha256": expected}
        )
        assert response.status_code == 200, response.text
        ident = response.json()["id"]

        def working_set():
            if sys.platform != "win32":
                return None
            result = subprocess.check_output(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-Process -Id {server.process.pid}).WorkingSet64",
                ],
                text=True,
            )
            return int(result.strip())

        samples = [working_set()]
        for index in range(128):
            response = client.put(
                "/api/uploads/" + ident,
                content=block,
                headers={"Upload-Offset": str(index * len(block))},
            )
            assert response.status_code == 200, response.text
            if index % 32 == 31:
                samples.append(working_set())
        response = client.post("/api/uploads/" + ident + "/complete", timeout=60)
        assert response.status_code == 200, response.text
        entry = response.json()["entry"]
        downloaded = hashlib.sha256()
        with client.stream("GET", "/api/files/" + entry + "/content", timeout=60) as stream:
            assert stream.status_code == 200
            for chunk in stream.iter_bytes(chunk_size=1024**2):
                downloaded.update(chunk)
        assert downloaded.hexdigest() == expected
        samples.append(working_set())
        measured = [value for value in samples if value is not None]
        if measured:
            growth = max(measured) - measured[0]
            assert growth < 128 * 1024**2, (
                f"Server memory grew by {growth} bytes for a streamed file"
            )
            print(
                f"1 GiB upload/download SHA-256 matched; observed working-set growth: {growth / 1024**2:.1f} MiB"
            )
        assert client.delete("/api/files/" + entry).status_code == 200
    finally:
        if client:
            client.close()
        server.stop()
