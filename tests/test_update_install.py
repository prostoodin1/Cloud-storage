import asyncio
import json
import zipfile

import pytest
from test_update_state import installation as installation

from fresh_storage.control import atomic_json
from fresh_storage.deployment import executable, extract_package, package_name, read_pointer
from fresh_storage.update_gate import UpdateGate, UpdateGateMiddleware
from fresh_storage.update_install import UpdateInstaller
from fresh_storage.update_release import create_key, sign_release
from fresh_storage.updates import UpdateClient, UpdateError


def prepare(tmp_path, controller):
    root = tmp_path / "program"
    old = root / "versions/0.9.2"
    old.mkdir(parents=True)
    (old / "CloudStorage.exe").write_bytes(b"old program")
    atomic_json(root / ".installation.json", {"format": 1, "product": "cloud-storage-fresh"})
    atomic_json(root / "current.json", {"format": 1, "version": "0.9.2"})
    cache = controller.config.parent / ".updates"
    folder = cache / ("0.9.3-" + "a" * 32)
    folder.mkdir(parents=True)
    archive = folder / package_name("0.9.3")
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("CloudStorage.exe", b"new program")
        bundle.writestr("components/zrok2.exe", b"optional transport")
    key = tmp_path / "signing.update-key.pem"
    public = create_key(key)
    manifest = folder / "manifest.json"
    sign_release(key, "0.9.3", "https://updates.example/0.9.3", [archive], manifest)
    client = UpdateClient("https://updates.example/manifest.json", public, cache, current="0.9.2")
    return root, client, client.parse(manifest.read_bytes()), folder


class ServiceFixture:
    def __init__(self, *, running=True, fail_new=False, fail_resume=False, on_start=None):
        self.value = self.value_for("0.9.2", False) if running else None
        self.fail_new, self.fail_resume, self.on_start = fail_new, fail_resume, on_start
        self.starts = []

    def value_for(self, version, paused):
        return {"version": version, "state": "running", "update_gate": {"paused": paused, "active_requests": 0}}

    def status(self):
        return self.value

    def drain(self, cancel):
        self.value["update_gate"]["paused"] = True

    def stop(self):
        self.value = None

    def start(self, program, version, *, probe=True):
        self.starts.append(version)
        self.value = self.value_for(version, probe)
        if self.on_start:
            self.on_start(version)
        if self.fail_new and version == "0.9.3":
            raise UpdateError("Fixture: failed new version")

    def resume(self):
        if self.fail_resume:
            self.fail_resume = False
            raise UpdateError("Fixture: interrupted after commit")
        self.value["update_gate"]["paused"] = False


def test_streaming_request_is_drained_to_final_body_not_just_response_headers():
    async def scenario():
        gate = UpdateGate()
        streaming, finish = asyncio.Event(), asyncio.Event()

        async def handler(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            if scope["path"] != "/health":
                streaming.set()
                await finish.wait()
            await send({"type": "http.response.body", "body": b"done", "more_body": False})

        middleware = UpdateGateMiddleware(handler, gate)
        sent = []

        async def send(value):
            sent.append(value)

        scope = {"type": "http", "path": "/api/files/test/content"}
        task = asyncio.create_task(middleware(scope, None, send))
        await streaming.wait()
        gate.pause(True)
        assert gate.snapshot() == {"paused": True, "active_requests": 1}
        await middleware(scope, None, send)
        assert any(value.get("status") == 503 for value in sent)
        await middleware({**scope, "path": "/health"}, None, send)
        assert gate.snapshot()["active_requests"] == 1
        finish.set()
        await task
        assert gate.snapshot()["active_requests"] == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("name", ["../escape.exe", "C:/escape.exe", "\\server\\file", "CON.exe", "foo/../escape.exe"])
def test_zip_paths_cannot_escape_or_replace_current_version(tmp_path, name):
    root = tmp_path / "install"
    root.mkdir()
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(name, b"bad")
    with pytest.raises(UpdateError):
        extract_package(root, "0.9.3", archive)
    assert not list((root / "versions").iterdir())
    assert not (tmp_path / "escape.exe").exists()


def test_signed_update_commits_only_after_probe_and_preserves_components_choice(installation, tmp_path):
    controller, _, _, _, _ = installation
    root, client, release, folder = prepare(tmp_path, controller)
    service = ServiceFixture()
    phases = []
    installer = UpdateInstaller(controller, root, client, service=service, checker=lambda *_: None)
    candidate = installer.apply(release, folder, phases.append)
    assert candidate == executable(root, "0.9.3")
    assert read_pointer(root) == "0.9.3"
    assert executable(root, "0.9.2").read_bytes() == b"old program"
    assert not (candidate.parent / "components").exists()
    assert phases.index("backed_up") < phases.index("probing") < phases.index("committed")
    assert service.status()["version"] == "0.9.3"
    assert service.status()["update_gate"]["paused"] is False


def test_failed_new_program_restores_private_state_and_old_program(installation, tmp_path):
    controller, _, _, state, files = installation
    root, client, release, folder = prepare(tmp_path, controller)
    original_config = controller.config.read_bytes()
    original_id = (state / ".server/instance.id").read_bytes()
    payload = files / "keep-owner-file"
    payload.write_bytes(b"must survive")

    def broken_migration(version):
        if version == "0.9.3":
            (state / ".server/instance.id").write_text("failed migration")

    service = ServiceFixture(fail_new=True, on_start=broken_migration)
    installer = UpdateInstaller(controller, root, client, service=service, checker=lambda *_: None)
    with pytest.raises(UpdateError, match="восстановлена"):
        installer.apply(release, folder)
    assert read_pointer(root) == "0.9.2"
    assert controller.config.read_bytes() == original_config
    assert (state / ".server/instance.id").read_bytes() == original_id
    assert payload.read_bytes() == b"must survive"
    assert service.starts == ["0.9.3", "0.9.2"]
    assert service.status()["update_gate"]["paused"] is False


def test_crash_after_commit_finishes_forward_without_rolling_back_customer_data(installation, tmp_path):
    controller, _, _, state, _ = installation
    root, client, release, folder = prepare(tmp_path, controller)
    service = ServiceFixture(fail_resume=True)
    installer = UpdateInstaller(controller, root, client, service=service, checker=lambda *_: None)
    with pytest.raises(UpdateError, match="Версия обновлена"):
        installer.apply(release, folder)
    assert read_pointer(root) == "0.9.3"
    assert json.loads(installer.journal.read_text())["phase"] == "committed"
    new_marker = state / ".server/new-version-state.json"
    new_marker.write_text("Preserve post-commit state")
    installer.recover()
    assert service.status()["version"] == "0.9.3"
    assert not service.status()["update_gate"]["paused"]
    assert new_marker.read_text() == "Preserve post-commit state"
    assert json.loads(installer.journal.read_text())["phase"] == "complete"


def test_update_of_stopped_server_keeps_it_stopped(installation, tmp_path):
    controller, *_ = installation
    root, client, release, folder = prepare(tmp_path, controller)
    service = ServiceFixture(running=False)
    UpdateInstaller(controller, root, client, service=service, checker=lambda *_: None).apply(release, folder)
    assert read_pointer(root) == "0.9.3"
    assert service.status() is None
