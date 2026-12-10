import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_process import ProcessServer, begin, complete
from test_storage import Mailbox, account, upload

from fresh_storage.app import create_app
from fresh_storage.database import Database
from fresh_storage.profile import change_storage, configure, load_profile
from fresh_storage.settings import Settings
from fresh_storage.volumes import VolumeError, prepare_volume


@pytest.fixture
def pooled(tmp_path):
    state = tmp_path / "state"
    roots = (tmp_path / "disk-a", tmp_path / "disk-b")
    for root in roots:
        prepare_volume(state, root)
    settings = Settings(state, minimum_free_bytes=0, storage_directories=roots)
    mailbox = Mailbox()
    app = create_app(settings, mailbox)
    return app, mailbox, settings, roots


def test_files_on_two_volumes_remain_private_and_delete_on_correct_disk(pooled):
    app, mailbox, settings, roots = pooled
    alice = account(app, mailbox, "alice@example.com")
    bob = account(app, mailbox, "bob@example.com")
    first, _ = upload(alice, b"a" * 1024, "first.bin")
    second, _ = upload(alice, b"b" * 1024, "second.bin")
    with app.state.db.connect() as db:
        items = [
            dict(db.execute("SELECT * FROM entries WHERE id=?", (entry,)).fetchone())
            for entry in (first, second)
        ]
    assert items[0]["volume"] != items[1]["volume"]
    for item in items:
        path = app.state.files.blob(item["owner"], item["id"])
        assert any(path.is_relative_to(root) for root in roots)
        assert not path.is_relative_to(settings.directory)
        assert bob.get("/api/files/" + item["id"] + "/content").status_code == 404
    assert alice.delete("/api/files/" + first).status_code == 200
    assert not app.state.files.blob(items[0]["owner"], first, items[0]["volume"]).exists()
    assert alice.get("/api/files/" + second + "/content").content == b"b" * 1024
    assert alice.get("/api/me").json()["used"] == 1024


def test_whole_file_must_fit_on_one_disk_and_shared_device_is_not_double_counted(
    pooled, monkeypatch
):
    app, mailbox, settings, _ = pooled
    client = account(app, mailbox, "capacity@example.com")
    monkeypatch.setattr(
        "fresh_storage.volumes.shutil.disk_usage",
        lambda path: SimpleNamespace(free=100, total=100, used=0),
    )
    response = client.post(
        "/api/uploads", json={"name": "too-large", "size": 101, "sha256": "0" * 64}
    )
    assert response.status_code == 507  # 100 + 100 is not one 200-byte disk.
    assert (
        client.post(
            "/api/uploads", json={"name": "reserved", "size": 70, "sha256": "0" * 64}
        ).status_code
        == 200
    )
    # Both fixture roots are on one physical test disk: 70 is reserved across both folders.
    assert len({root.stat().st_dev for root in settings.storage_directories}) == 1
    assert (
        client.post(
            "/api/uploads", json={"name": "overbooked", "size": 31, "sha256": "0" * 64}
        ).status_code
        == 507
    )


def test_missing_or_replaced_disk_fails_closed_without_creating_data(pooled):
    app, mailbox, settings, roots = pooled
    client = account(app, mailbox, "offline@example.com")
    entry, ident = upload(client)
    with app.state.db.connect() as db:
        item = db.execute("SELECT * FROM entries WHERE id=?", (entry,)).fetchone()
    root = app.state.files.pool.roots[item["volume"]]
    marker = root / ".server" / "volume.json"
    original = marker.read_bytes()
    marker.unlink()
    assert client.get("/api/files/" + entry + "/content").status_code == 503
    with pytest.raises(VolumeError):
        create_app(settings, mailbox)
    assert not marker.exists()  # Runtime does not initialize a replacement disk.
    marker.write_bytes(original)
    assert client.get("/api/files/" + entry + "/content").content == b"Hello cloud"
    assert client.get("/api/uploads/" + ident).json()["volume"] == item["volume"]


def test_copy_server_to_new_paths_preserves_accounts_bytes_and_links(pooled, tmp_path):
    app, mailbox, settings, roots = pooled
    client = account(app, mailbox, "portable@example.com")
    entry, _ = upload(client, b"Portable server", "move.txt")
    shared = (
        client.post("/api/files/" + entry + "/shares", json={"hours": 24})
        .json()["url"]
        .split("/s/")[1]
    )
    state = tmp_path / "other-computer" / "accounts"
    # SQLite backup creates a consistent metadata snapshot without copying a live WAL.
    (state / ".server").mkdir(parents=True)
    for path in (settings.directory / ".server").iterdir():
        if not path.name.startswith("storage.sqlite3") and path.name != "run.lock":
            shutil.copy2(path, state / ".server" / path.name)
    with (
        sqlite3.connect(settings.directory / ".server" / "storage.sqlite3") as source,
        sqlite3.connect(state / ".server" / "storage.sqlite3") as target,
    ):
        source.backup(target)
    copied = tuple(tmp_path / "other-computer" / ("new-disk-" + str(index)) for index in range(2))
    for source, target in zip(roots, copied, strict=True):
        shutil.copytree(source, target)
    moved = create_app(replace(settings, directory=state, storage_directories=copied), mailbox)
    with TestClient(moved) as other:
        other.cookies.update(client.cookies)
        assert other.get("/api/me").status_code == 200
        assert other.get("/api/files/" + entry + "/content").content == b"Portable server"
        assert other.get("/api/public/" + shared + "/content").content == b"Portable server"
        assert all("other-computer" in str(root) for root in moved.state.files.pool.roots.values())


def test_volume_cannot_be_adopted_by_another_server(pooled, tmp_path):
    _, _, _, roots = pooled
    with pytest.raises(RuntimeError, match="another server"):
        prepare_volume(tmp_path / "unrelated-server", roots[0])


def test_legacy_database_migration_is_additive(tmp_path):
    from fresh_storage.database import SCHEMA

    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as old:
        old.executescript(SCHEMA)
        old.execute("INSERT INTO users VALUES('user','old@example.com','hash',1,1,1)")
    Database(path)
    Database(path)  # Migration can be repeated after any restart.
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT email FROM users").fetchone()[0] == "old@example.com"
        for table in ("entries", "uploads", "garbage"):
            assert "volume" in {
                row[1] for row in connection.execute("PRAGMA table_info(" + table + ")")
            }


def test_terminal_setup_config_is_relative_and_portable(tmp_path, monkeypatch):
    original = tmp_path / "installation-one"
    config = original / "server.json"
    answers = iter(
        [
            "My public server",
            "state",
            "disk-one",
            "disk-two",
            "",
            "8899",
            "https://storage.example.com",
            "",
            "да",
        ]
    )
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    configure(config)
    values = json.loads(config.read_text(encoding="utf-8"))
    assert values["storage"] == ["disk-one", "disk-two"]
    assert values["state"] == "state"
    assert "password" not in values and "mail_config" not in values
    elsewhere = tmp_path / "installation-two"
    shutil.copytree(original, elsewhere)
    settings, host, port, mail = load_profile(elsewhere / "server.json")
    assert settings.directory == elsewhere / "state"
    assert settings.storage_directories == (elsewhere / "disk-one", elsewhere / "disk-two")
    assert port == 8899 and host == "127.0.0.1" and mail is None
    create_app(settings, Mailbox())
    with pytest.raises(ValueError, match="already exists"):
        configure(config)


def test_folder_deletion_and_cancel_clean_exact_volume(pooled):
    app, mailbox, _, _ = pooled
    client = account(app, mailbox, "cleanup@example.com")
    folder = client.post("/api/folders", json={"name": "folder"}).json()["id"]
    response = client.post(
        "/api/uploads", json={"name": "unfinished", "parent": folder, "size": 5, "sha256": "0" * 64}
    )
    item = response.json()
    path = app.state.files.stage(item["id"], item["volume"])
    assert (
        client.put(
            "/api/uploads/" + item["id"], content=b"abc", headers={"Upload-Offset": "0"}
        ).status_code
        == 200
    )
    assert client.delete("/api/files/" + folder).status_code == 200
    assert not path.exists()
    item = client.post(
        "/api/uploads", json={"name": "cancel", "size": 5, "sha256": "0" * 64}
    ).json()
    path = app.state.files.stage(item["id"], item["volume"])
    assert path.exists()
    assert client.delete("/api/uploads/" + item["id"]).status_code == 200
    assert not path.exists()


def test_configured_volume_lease_prevents_second_copied_profile(pooled, tmp_path):
    app, mailbox, settings, _ = pooled
    other_state = tmp_path / "second-state"
    shutil.copytree(settings.directory, other_state)
    other = create_app(replace(settings, directory=other_state), mailbox)
    with TestClient(app):
        with pytest.raises(RuntimeError, match="another process"):
            with TestClient(other):
                pass


def test_capacity_on_distinct_devices_and_no_cross_disk_file_split(pooled, monkeypatch):
    app, mailbox, _, _ = pooled
    client = account(app, mailbox, "separate-devices@example.com")
    monkeypatch.setattr(app.state.files.pool, "device", lambda ident: ident)
    monkeypatch.setattr(
        "fresh_storage.volumes.shutil.disk_usage",
        lambda path: SimpleNamespace(free=100, total=100, used=0),
    )
    uploads = []
    for name in ("one", "two"):
        response = client.post("/api/uploads", json={"name": name, "size": 70, "sha256": "0" * 64})
        assert response.status_code == 200, response.text
        uploads.append(response.json())
    assert uploads[0]["volume"] != uploads[1]["volume"]
    assert (
        client.post(
            "/api/uploads", json={"name": "cannot-split", "size": 31, "sha256": "0" * 64}
        ).status_code
        == 507
    )


def test_add_storage_and_refuse_removing_used_disk(tmp_path, monkeypatch):
    config = tmp_path / "server.json"
    answers = iter(["", "state", "disk-one", "", "", "", "", "да"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    configure(config)
    change_storage(config, tmp_path / "disk-two")
    settings, _, _, _ = load_profile(config)
    mailbox = Mailbox()
    app = create_app(settings, mailbox)
    client = account(app, mailbox, "add@example.com")
    entry, _ = upload(client)
    with app.state.db.connect() as db:
        ident = db.execute("SELECT volume FROM entries WHERE id=?", (entry,)).fetchone()[0]
    used = app.state.files.pool.roots[ident]
    original = config.read_bytes()
    with pytest.raises(ValueError, match="still contains"):
        change_storage(config, used, remove=True)
    assert config.read_bytes() == original
    unused = next(root for root in settings.storage_directories if root != used)
    change_storage(config, unused, remove=True)
    current, _, _, _ = load_profile(config)
    assert current.storage_directories == (used,)
    assert unused.exists()  # Configuration removal never deletes a user's directory.


def test_real_process_loads_portable_config_and_restarts_with_two_storage_roots(tmp_path):
    state = tmp_path / "state"
    roots = (tmp_path / "drive-one", tmp_path / "drive-two")
    for root in roots:
        prepare_volume(state, root)
    server = ProcessServer(state)
    config = tmp_path / "server.json"
    config.write_text(
        json.dumps(
            {
                "format": 1,
                "state": "state",
                "storage": ["drive-one", "drive-two"],
                "public_url": server.origin,
                "port": server.port,
            }
        ),
        encoding="utf-8",
    )
    server.profile = config
    client = None
    try:
        server.start()
        client = server.account("configured@example.com")
        entries = []
        for index in range(2):
            payload = bytes([index]) * 1024**2
            ident = begin(client, str(index) + ".bin", payload)
            assert (
                client.put(
                    "/api/uploads/" + ident, content=payload, headers={"Upload-Offset": "0"}
                ).status_code
                == 200
            )
            entries.append((complete(client, ident), payload))
        with sqlite3.connect(state / ".server" / "storage.sqlite3") as db:
            assert (
                db.execute(
                    "SELECT count(DISTINCT volume) FROM entries WHERE kind='file'"
                ).fetchone()[0]
                == 2
            )
        server.stop()
        server.start()
        assert client.get("/api/me").status_code == 200
        for entry, payload in entries:
            assert client.get("/api/files/" + entry + "/content").content == payload
    finally:
        server.stop()
        if client:
            client.close()


def test_change_storage_requires_stopped_server(tmp_path, monkeypatch):
    config = tmp_path / "server.json"
    answers = iter(["", "state", "disk-one", "", "", "", "", "да"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    configure(config)
    settings, _, _, _ = load_profile(config)
    app = create_app(settings, Mailbox())
    before = config.read_bytes()
    with TestClient(app):
        with pytest.raises(RuntimeError, match="another process"):
            change_storage(config, tmp_path / "new-disk")
    assert before == config.read_bytes()
    assert not (tmp_path / "new-disk").exists()


def test_actual_cli_starts_with_selected_folders_and_own_configuration(tmp_path):
    state, volume = tmp_path / "state", tmp_path / "my-disk"
    prepare_volume(state, volume)

    class CLIProcess(ProcessServer):
        def launch(self):
            self.log = (tmp_path / "cli.log").open("ab")
            environment = dict(os.environ)
            environment.update(
                {
                    "SMTP_HOST": "127.0.0.1",
                    "SMTP_PORT": "9",
                    "SMTP_FROM": "fixture@example.com",
                    "SMTP_USER": "fixture",
                    "SMTP_PASSWORD": "unused-test-placeholder",
                }
            )
            self.process = subprocess.Popen(
                [sys.executable, "-m", "fresh_storage", "--config", str(self.profile)],
                stdout=self.log,
                stderr=subprocess.STDOUT,
                env=environment,
            )

    server = CLIProcess(state)
    server.profile = tmp_path / "server.json"
    server.profile.write_text(
        json.dumps(
            {
                "format": 1,
                "state": "state",
                "storage": ["my-disk"],
                "public_url": server.origin,
                "port": server.port,
                "signup": False,
            }
        ),
        encoding="utf-8",
    )
    try:
        server.start()
        import httpx

        assert httpx.get(server.origin + "/health").json()["status"] == "ok"
        assert httpx.get(server.origin + "/api/me").status_code == 401
        response = httpx.post(server.origin + "/api/register", json={"email": "nobody@example.com"})
        assert response.status_code == 403  # No SMTP message is attempted by this smoke test.
        assert (state / ".server" / "storage.sqlite3").exists()
        assert (volume / ".server" / "volume.json").exists()
    finally:
        server.stop()


def test_storage_cannot_be_placed_under_public_web_assets(tmp_path):
    from pathlib import Path

    import fresh_storage

    unsafe = Path(fresh_storage.__file__).parent / "web" / "private-data"
    assert not unsafe.exists()
    with pytest.raises(ValueError, match="outside the program"):
        create_app(Settings(unsafe), Mailbox())
    with pytest.raises(ValueError, match="outside the program"):
        prepare_volume(tmp_path / "state", unsafe)
    assert not unsafe.exists()


def test_setup_can_reference_local_smtp_without_bundling_credentials(tmp_path, monkeypatch):
    config = tmp_path / "instance" / "server.json"
    private = tmp_path / "private" / "mail.json"
    answers = iter(["", "state", "data", "", "", "", "", "да"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    configure(config, private)
    _, _, _, mail = load_profile(config)
    assert mail == private
    contents = config.read_text(encoding="utf-8")
    assert "SMTP_PASSWORD" not in contents and "SMTP_USER" not in contents
