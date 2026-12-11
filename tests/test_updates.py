import asyncio
import base64
import hashlib
import json
import os
import threading
import time
from collections import namedtuple
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from textual.widgets import Button, ProgressBar, Static

from fresh_storage.tui import ServerPanel
from fresh_storage.update_release import create_key, load_key, public_key, sign_release
from fresh_storage.update_ui import UpdateScreen
from fresh_storage.updates import UpdateCancelled, UpdateClient, UpdateError


@contextmanager
def update_server(tmp_path, *, corrupt=False, truncated=False, newest=True, download_gate=None, chunk_delay=0.005):
    key = Ed25519PrivateKey.generate()
    public = base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )).decode()
    files = {"server.whl": b"server-data\0" * 32768, "zrok.zip": b"zrok-data\0" * 32768}
    bodies = dict(files)
    if corrupt:
        bodies["zrok.zip"] = b"X" * len(files["zrok.zip"])
    if truncated:
        bodies["zrok.zip"] = bodies["zrok.zip"][:-100]
    requested = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            requested.append(self.path)
            body = envelope if self.path == "/manifest.json" else bodies[self.path[1:]]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.path != "/manifest.json" and download_gate is not None:
                download_gate.wait(5)
            try:
                for offset in range(0, len(body), 16384):
                    self.wfile.write(body[offset:offset + 16384])
                    self.wfile.flush()
                    if self.path != "/manifest.json":
                        time.sleep(chunk_delay)
            except (BrokenPipeError, ConnectionResetError):
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{httpd.server_port}"
    data = {
        "schema": 1, "product": "cloud-storage-fresh", "channel": "stable",
        "version": "0.10.0" if newest else "0.8.0",
        "files": [{"name": name, "url": url + "/" + name, "size": len(body),
                   "sha256": hashlib.sha256(body).hexdigest()} for name, body in files.items()],
    }

    def sign(value):
        payload = json.dumps(value).encode()
        return json.dumps({"payload": base64.b64encode(payload).decode(),
                           "signature": base64.b64encode(key.sign(payload)).decode()}).encode()

    envelope = sign(data)
    client = UpdateClient(url + "/manifest.json", public, tmp_path / ".updates", allow_local_http=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield client, files, requested, data, sign
    finally:
        if download_gate is not None:
            download_gate.set()
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)


def test_real_signed_two_file_download_and_config_preservation(tmp_path):
    config = tmp_path / "server.json"
    config.write_text('{"identity":"keep-me","storage":"my-disk"}')
    original = config.read_bytes()
    with update_server(tmp_path) as (client, files, requested, _, _):
        release = client.check()
        events = []
        directory = client.download(release, lambda *args: events.append(args))
        assert requested == ["/manifest.json", "/server.whl", "/zrok.zip"]
        for item in release.files:
            assert (directory / item.name).read_bytes() == files[item.name]
            phases = [event[1] for event in events if event[0].name == item.name]
            assert phases[0] == "downloading" and phases[-2:] == ["verifying", "complete"]
            assert any(0 < event[2] < item.size for event in events if event[0].name == item.name)
        ready = json.loads((client.cache / "ready.json").read_text())
        assert ready["directory"] == directory.name
        assert config.read_bytes() == original


@pytest.mark.parametrize("mode", ["corrupt", "truncated", "cancel"])
def test_incomplete_download_never_becomes_ready(tmp_path, mode):
    with update_server(tmp_path, corrupt=mode == "corrupt", truncated=mode == "truncated") as (client, *_):
        cancel = threading.Event()

        def report(item, phase, received, speed):
            if mode == "cancel" and received > 0:
                cancel.set()

        with pytest.raises(UpdateCancelled if mode == "cancel" else UpdateError):
            client.download(client.check(), report, cancel)
        assert not (client.cache / "ready.json").exists()
        assert list(client.cache.iterdir()) == []


def test_signature_paths_downgrade_and_transport_checks(tmp_path):
    with update_server(tmp_path, newest=False) as (client, _, requested, data, sign):
        assert client.check() is None
        assert requested == ["/manifest.json"]
        bad = json.loads(sign(data))
        bad["signature"] = base64.b64encode(b"0" * 64).decode()
        with pytest.raises(UpdateError, match="Подпись"):
            client.parse(json.dumps(bad).encode())
        for name in ["../escape", "C:escape", "CON.zip", "manifest.json", "file."]:
            data["files"][0]["name"] = name
            with pytest.raises(UpdateError):
                client.parse(sign(data))
        with pytest.raises(UpdateError):
            UpdateClient(client.url, "bad", tmp_path)
        with pytest.raises(UpdateError):
            client.download(client.parse(sign({**data, "files": [{**data["files"][1]}]})), lambda *_: None)


def test_startup_check_and_real_per_file_ui(tmp_path):
    gate = threading.Event()
    with update_server(tmp_path, download_gate=gate) as (client, _, requested, _, _):
        async def scenario():
            app = ServerPanel(tmp_path / "server.json", update_client=client)
            async with app.run_test(size=(120, 45)) as pilot:
                deadline = time.monotonic() + 8
                while not isinstance(app.screen, UpdateScreen) and time.monotonic() < deadline:
                    await pilot.pause(0.05)
                assert isinstance(app.screen, UpdateScreen)
                screen = app.screen
                await pilot.pause()
                await pilot.click("#update-download")
                assert screen.downloading
                assert screen.query_one("#update-download", Button).disabled
                assert screen.query_one("#spin-0").styles.visibility == "visible"
                frame = screen.query_one("#spin-0").render()
                await pilot.pause(0.15)
                assert screen.query_one("#spin-0").render() != frame
                gate.set()
                # Poll the actual worker. Completion is not inferred from a fixed delay.
                deadline = time.monotonic() + 8
                while screen.downloading and time.monotonic() < deadline:
                    await pilot.pause(0.05)
                assert not screen.downloading
                for index, item in enumerate(screen.release.files):
                    assert screen.query_one(f"#bar-{index}", ProgressBar).progress == item.size
                    assert "SHA-256 совпала" in str(screen.query_one(f"#bytes-{index}", Static).render())
                    assert screen.query_one(f"#spin-{index}").styles.visibility == "hidden"
                assert "Все файлы получены" in str(screen.query_one("#update-result", Static).render())
                app.save_screenshot(path=str(tmp_path), filename="update-complete.svg")
                await pilot.resize_terminal(80, 24)
                await pilot.pause()
                await pilot.press("escape")
                assert not isinstance(app.screen, UpdateScreen)
                assert "Доступно обновление" in str(app.query_one("#update-status", Static).render())
            assert requested == ["/manifest.json", "/server.whl", "/zrok.zip"]

        asyncio.run(scenario())


def test_missing_source_is_not_reported_as_latest(tmp_path):
    async def scenario():
        app = ServerPanel(tmp_path / "server.json")
        async with app.run_test() as pilot:
            await pilot.pause()
            assert "источник ещё не настроен" in str(app.query_one("#update-status", Static).render())
    asyncio.run(scenario())


def test_publisher_signs_actual_artifacts_and_preserves_existing_key(tmp_path):
    key = tmp_path / "release.update-key.pem"
    public = create_key(key)
    original = key.read_bytes()
    with pytest.raises(FileExistsError):
        create_key(key)
    assert key.read_bytes() == original
    artifact = tmp_path / "server.whl"
    artifact.write_bytes(b"actual artifact")
    output = tmp_path / "manifest.json"
    assert sign_release(key, "0.10.0", "https://example.com/v0.10.0", [artifact], output) == public
    client = UpdateClient("https://example.com/manifest.json", public, tmp_path / "cache")
    release = client.parse(output.read_bytes())
    assert release.files[0].sha256 == hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert release.files[0].size == artifact.stat().st_size


def test_disk_full_and_forged_file_list_do_not_start_downloads(tmp_path, monkeypatch):
    from dataclasses import replace

    with update_server(tmp_path) as (client, _, requested, _, _):
        release = client.check()
        forged = replace(release, files=(replace(release.files[0], url="https://example.com/evil"),))
        with pytest.raises(UpdateError, match="изменился"):
            client.download(forged, lambda *_: None)
        usage = namedtuple("Usage", "total used free")
        monkeypatch.setattr("fresh_storage.updates.shutil.disk_usage", lambda _: usage(100, 100, 0))
        with pytest.raises(UpdateError, match="Недостаточно места"):
            client.download(release, lambda *_: None)
        assert requested == ["/manifest.json"]
        assert not (client.cache / "ready.json").exists()


def test_update_check_failure_leaves_panel_usable_and_retry_succeeds(tmp_path):
    class Offline:
        def check(self):
            raise UpdateError("Тест: нет сети")

    async def scenario():
        app = ServerPanel(tmp_path / "server.json", update_client=Offline())
        async with app.run_test() as pilot:
            await pilot.pause()
            assert "нет сети" in str(app.query_one("#update-status", Static).render())
            assert not app.query_one("#check-updates", Button).disabled
            await pilot.press("2")
            assert app.query_one("#volumes").is_mounted
            with update_server(tmp_path) as (client, *_):
                app.update_client = client
                await app.check_updates()
                await pilot.pause()
                assert isinstance(app.screen, UpdateScreen)
                await pilot.press("escape")

    asyncio.run(scenario())


def test_source_config_rejects_plain_http_and_does_not_change_config(tmp_path):
    path = tmp_path / "update-source.json"
    path.write_text(json.dumps({"manifest_url": "http://127.0.0.1/manifest.json", "public_key": "bad"}))
    original = path.read_bytes()
    with pytest.raises(UpdateError, match="HTTPS"):
        UpdateClient.from_config(tmp_path / "server.json")
    assert path.read_bytes() == original


def test_cached_bytes_are_reverified_before_reuse_and_repaired_if_modified(tmp_path):
    with update_server(tmp_path) as (client, files, requested, _, _):
        release = client.check()
        directory = client.download(release, lambda *_: None)
        assert client.verify_download(release, directory) == directory
        assert client.download(release, lambda *_: None) == directory
        assert requested == ["/manifest.json", "/server.whl", "/zrok.zip"]
        (directory / "server.whl").write_bytes(b"X" * len(files["server.whl"]))
        with pytest.raises(UpdateError, match="изменился"):
            client.verify_download(release, directory)
        repaired = client.download(release, lambda *_: None)
        assert repaired != directory
        assert (repaired / "server.whl").read_bytes() == files["server.whl"]
        assert requested[-2:] == ["/server.whl", "/zrok.zip"]


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_release_signer_can_be_protected_by_windows_without_plaintext_key(tmp_path):
    key = tmp_path / "release.update-key.dpapi"
    public = create_key(key)
    assert b"PRIVATE KEY" not in key.read_bytes()
    assert public_key(load_key(key)) == public
    original = key.read_bytes()
    with pytest.raises(FileExistsError):
        create_key(key)
    assert key.read_bytes() == original


def test_builtin_channel_needs_no_manual_config_but_local_override_takes_priority(tmp_path, monkeypatch):
    with update_server(tmp_path) as (fixture, _, _, _, _):
        public = __import__("base64").b64encode(fixture.key.public_bytes_raw()).decode()
    channel = tmp_path / "bundled-channel.json"
    channel.write_text(json.dumps({"manifest_url": "https://updates.example/stable/manifest.json", "public_key": public}))
    monkeypatch.setattr("fresh_storage.updates.BUILTIN_CHANNEL", channel)
    profile = tmp_path / "profile/server.json"
    client = UpdateClient.from_config(profile)
    assert client.url == "https://updates.example/stable/manifest.json"
    assert client.cache == profile.parent / ".updates"
    profile.parent.mkdir()
    (profile.parent / "update-source.json").write_text(json.dumps({"manifest_url": "https://own.example/manifest.json", "public_key": public}))
    assert UpdateClient.from_config(profile).url == "https://own.example/manifest.json"
