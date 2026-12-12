import json
import os
import socket
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from test_storage import Mailbox, account, upload

from fresh_storage.app import create_app
from fresh_storage.manager import ServerController, create_profile
from fresh_storage.tui import free_port
from fresh_storage.update_state import restore, snapshot, verify_snapshot
from fresh_storage.updates import UpdateError


@pytest.fixture
def installation(tmp_path):
    config = tmp_path / "installation" / "server.json"
    state, files = tmp_path / "state", tmp_path / "owner-disk"
    port = free_port()
    create_profile(config, "Owner server", state, [files], port, f"http://127.0.0.1:{port}")
    controller = ServerController(config)
    settings, *_ = controller.profile()
    mail = Mailbox()
    app = create_app(replace(settings, minimum_free_bytes=0), mail)
    return controller, app, mail, state, files


def test_real_account_session_file_and_zrok_identity_survive_rollback(installation):
    controller, app, mail, state, files = installation
    alice = account(app, mail, "owner@example.com")
    entry, _ = upload(alice, b"Owner file bytes", "keep.txt")
    config = controller.config.read_bytes()
    ident = (state / ".server/instance.id").read_bytes()
    zrok = state / ".server/zrok2/profiles/own/.zrok2/environment.json"
    zrok.parent.mkdir(parents=True)
    zrok.write_text('{"fixture_identity":"preserve-this-identity"}')
    saved = snapshot(controller)
    assert verify_snapshot(controller, saved)["version"]
    # Simulate a failed migration, after the backup, without touching file payloads.
    with closing(sqlite3.connect(state / ".server/storage.sqlite3")) as db:
        db.execute("DELETE FROM sessions")
        db.execute("UPDATE users SET enabled=0")
        db.commit()
    zrok.write_text('{"fixture_identity":"broken-by-failed-migration"}')
    altered = json.loads(controller.config.read_text())
    altered["name"] = "Broken migration"
    controller.config.write_text(json.dumps(altered))
    extra = files / "owner-created-after-backup.txt"
    extra.write_text("Never roll back owner payloads")
    failed = restore(controller, saved)
    assert failed.is_dir()  # Failed state is retained, not destructively discarded.
    assert controller.config.read_bytes() == config
    assert (state / ".server/instance.id").read_bytes() == ident
    assert "preserve-this-identity" in zrok.read_text()
    assert extra.read_text() == "Never roll back owner payloads"
    # Existing signed-in session and original file remain usable, not just row counts.
    recovered = create_app(replace(controller.profile()[0], minimum_free_bytes=0), mail)
    client = TestClient(recovered)
    client.cookies.update(alice.cookies)
    response = client.get("/api/files/" + entry + "/content")
    assert response.status_code == 200 and response.content == b"Owner file bytes"


def test_corrupt_snapshot_rejected_before_changing_state(installation):
    controller, _, _, state, _ = installation
    saved = snapshot(controller)
    original = (state / ".server/instance.id").read_bytes()
    (saved / "private/instance.id").write_text("corrupted")
    with pytest.raises(UpdateError, match="повреждена"):
        restore(controller, saved)
    assert (state / ".server/instance.id").read_bytes() == original


def test_live_process_or_bound_port_prevents_backup(installation):
    controller, _, _, state, _ = installation
    runtime = state / ".server/runtime.json"
    runtime.write_text(json.dumps({"pid": os.getpid()}))
    with pytest.raises(UpdateError, match="остановки"):
        snapshot(controller)
    runtime.unlink()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", controller.profile()[2]))
        listener.listen()
        with pytest.raises(UpdateError, match="Порт"):
            snapshot(controller)


def test_wrong_installation_cannot_restore_another_backup(installation, tmp_path):
    controller, _, _, _, _ = installation
    saved = snapshot(controller)
    other = ServerController(tmp_path / "other/server.json")
    with pytest.raises(UpdateError, match="не принадлежит"):
        verify_snapshot(other, saved)


def test_restore_uses_saved_profile_even_if_current_config_is_broken(installation):
    controller, _, _, _, _ = installation
    original = controller.config.read_bytes()
    saved = snapshot(controller)
    controller.config.write_text("{failed migration")
    restore(controller, saved)
    assert controller.config.read_bytes() == original


def test_missing_private_folder_can_be_recovered(installation):
    controller, _, _, state, _ = installation
    original = (state / ".server/instance.id").read_bytes()
    saved = snapshot(controller)
    (state / ".server").rename(state / ".server.lost-by-failed-migration")
    assert restore(controller, saved) is None
    assert (state / ".server/instance.id").read_bytes() == original


def test_managed_network_identity_and_encrypted_profile_survive_rollback(installation):
    from fresh_storage.network_client import NetworkClient, canonical, protected_write

    controller, _, _, state, _ = installation
    client = NetworkClient(state)
    ident = client.ident
    protected_write(
        client.binding_path,
        canonical(
            {
                "installation": ident,
                "url": "https://assigned.example.com",
                "token": "per-install-fixture",
            }
        ),
    )
    with client.native_profile() as root:
        folder = root / ".zrok2"
        folder.mkdir()
        (folder / "environment.json").write_text('{"fixture_identity":"keep"}')
    expected = client.profile_path.read_bytes()
    saved = snapshot(controller)
    protected_write(client.binding_path, canonical({"installation": "broken"}))
    client.profile_path.unlink()
    restore(controller, saved)
    restored = NetworkClient(state)
    assert restored.ident == ident
    assert restored.binding()["url"] == "https://assigned.example.com"
    assert restored.profile_path.read_bytes() == expected
    with restored.native_profile() as root:
        assert (
            json.loads((root / ".zrok2/environment.json").read_text())["fixture_identity"] == "keep"
        )
