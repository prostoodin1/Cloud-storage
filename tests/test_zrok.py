import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from fresh_storage.database import Database, now
from fresh_storage.manager import create_profile
from fresh_storage.profile import load_profile
from fresh_storage.tui import free_port
from fresh_storage.zrok import ZrokConfig, endpoint_message, origin


def test_real_v2_structured_endpoint_and_unrelated_logs():
    actual = {
        "level": "INFO",
        "msg": "access your zrok share at the following endpoints:\n cloud-storage-test.shares.zrok.io",
    }
    assert endpoint_message(json.dumps(actual)) == "https://cloud-storage-test.shares.zrok.io"
    assert (
        endpoint_message(
            "INFO access your zrok share at the following endpoints:\n https://abc.example.org"
        )
        == "https://abc.example.org"
    )
    assert endpoint_message('{"msg":"api error https://api-v2.zrok.io"}') is None
    assert endpoint_message("[]") is None
    assert endpoint_message('{"msg":null}') is None
    for url in [
        "http://example.org",
        "https://user:secret@example.org",
        "https://example.org/a",
        "https://example.org/?token=x",
    ]:
        with pytest.raises(ValueError):
            origin(url)


def test_settings_are_public_token_is_not_saved_and_failed_enable_is_redacted(
    tmp_path, monkeypatch
):
    z = ZrokConfig(tmp_path)
    z.save(True, "https://api-v2.zrok.io", "public", "cloud-storage-test")
    monkeypatch.setattr(z, "verify_binary", lambda: None)
    monkeypatch.setattr(z, "enabled_environment", lambda: False)
    secret = "fixture-token-DO-NOT-LOG"
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout=secret, stderr=secret),
    )
    with pytest.raises(RuntimeError) as error:
        z.enable(secret)
    assert secret not in str(error.value)
    assert secret not in z.path.read_text()
    for name in ["../bad", "--flag", "a b", "a;whoami"]:
        with pytest.raises(ValueError):
            z.save(True, "https://api-v2.zrok.io", "public", name)


def test_busy_names_and_unverified_binary_fail_closed(tmp_path, monkeypatch):
    z = ZrokConfig(tmp_path)
    z.save(True, "https://api-v2.zrok.io", "public", "my-server")
    z.binary.parent.mkdir(parents=True)
    z.binary.write_bytes(b"wrong executable")
    with pytest.raises(ValueError, match="контрольная сумма"):
        z.verify_binary()
    monkeypatch.setattr(
        z,
        "names",
        lambda: [
            {
                "name": "my-server",
                "namespaceToken": "public",
                "reserved": True,
                "shareToken": "other-share",
            }
        ],
    )
    with pytest.raises(ValueError, match="уже используется"):
        z.reserve()


def test_recovery_only_removes_exact_owned_share(tmp_path, monkeypatch):
    z = ZrokConfig(tmp_path)
    z.folder.mkdir(parents=True)
    (z.folder / "active.json").write_text(json.dumps({"token": "ours"}))
    monkeypatch.setattr(z, "names", lambda: [{"shareToken": "ours"}, {"shareToken": "foreign"}])
    calls = []
    monkeypatch.setattr(z, "run", lambda args, **kw: calls.append(args))
    z.cleanup_previous()
    assert calls == [["delete", "share", "ours"]]
    assert not (z.folder / "active.json").exists()


def test_zrok_auto_start_keeps_sessions_at_same_public_origin(tmp_path, monkeypatch):
    from fresh_storage import cli, zrok

    config = tmp_path / "server.json"
    port = free_port()
    create_profile(
        config, "test", tmp_path / "state", [tmp_path / "disk"], port, f"http://127.0.0.1:{port}"
    )
    settings, *_ = load_profile(config)
    ZrokConfig(settings.directory).save(True, "https://api-v2.zrok.io", "public", "test-cloud")
    db = Database(settings.directory / ".server" / "storage.sqlite3")
    with db.transaction() as con:
        con.execute(
            "INSERT INTO users(id,email,password,verified,created) VALUES('u','a@example.com','unused',1,?)",
            (now(),),
        )
    record = []

    class Relay:
        url = "https://test-cloud.shares.zrok.io"
        temporary = False

        def __init__(self, *args):
            record.append("opened")

        def watch(self, server):
            pass

        def close(self):
            record.append("closed")

    class Server:
        def __init__(self, config):
            assert config.app.state.accounts.settings.origin == Relay.url

        def run(self):
            pass

    monkeypatch.setattr(zrok, "ZrokTunnel", Relay)
    monkeypatch.setattr(cli, "configured_mailer", lambda path: SimpleNamespace())
    monkeypatch.setattr(cli.uvicorn, "Server", Server)
    monkeypatch.setattr(sys, "argv", ["cloud-storage", "--config", str(config)])
    assert cli.main() == 0
    with db.transaction() as con:
        con.execute(
            "INSERT INTO sessions(hash,user,csrf,expires) VALUES('remember','u','csrf',?)",
            (now() + 3600,),
        )
    assert cli.main() == 0
    with db.connect() as con:
        assert con.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1
    assert record == ["opened", "closed", "opened", "closed"]


def test_terminal_zrok_tab_and_saved_preferences(tmp_path):
    import asyncio

    from textual.widgets import Checkbox, Input, TabbedContent

    from fresh_storage.tui import ServerPanel

    path = tmp_path / "server.json"
    create_profile(
        path, "test", tmp_path / "state", [tmp_path / "disk"], free_port(), "http://127.0.0.1:8800"
    )

    async def scenario():
        app = ServerPanel(path)
        async with app.run_test(size=(150, 55)) as pilot:
            await pilot.press("5")
            assert app.query_one("#tabs", TabbedContent).active == "zrok"
            assert app.query_one("#zrok-token", Input).password
            app.query_one("#zrok-name", Input).value = "my-cloud-storage"
            app.query_one("#zrok-auto", Checkbox).value = True
            from textual.widgets import Collapsible

            app.query_one("#zrok-advanced", Collapsible).collapsed = False
            await pilot.pause()
            app.query_one("#zrok-save").scroll_visible(animate=False)
            await pilot.pause()
            await pilot.click("#zrok-save")
            for _ in range(50):
                if ZrokConfig(tmp_path / "state").path.exists():
                    break
                await pilot.pause(0.05)
            assert ZrokConfig(tmp_path / "state").read()["name"] == "my-cloud-storage"
            assert ZrokConfig(tmp_path / "state").read()["enabled"] is True

    asyncio.run(scenario())


def test_shutdown_keeps_control_until_tunnel_and_mesh_are_closed(tmp_path):
    from fastapi.testclient import TestClient

    from fresh_storage.app import create_app
    from fresh_storage.settings import Settings

    calls = []

    class Tunnel:
        temporary = False

        def close(self):
            calls.append("tunnel")

    class Mesh:
        async def start(self):
            pass

        async def close(self):
            calls.append("mesh")

    app = create_app(Settings(tmp_path), SimpleNamespace())
    app.state.public_tunnel = Tunnel()
    app.state.mesh_node = Mesh()
    app.state.control_factory = lambda: SimpleNamespace(close=lambda: calls.append("control"))
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    assert calls == ["tunnel", "mesh", "control"]


def test_selfhost_uses_separate_profile_per_api_without_changing_cloud(tmp_path):
    import os

    original = os.environ.get("USERPROFILE")
    z = ZrokConfig(tmp_path)
    cloud_profile = z.profile_root()
    z.save(True, "https://api.our-zrok.example", "public", "cloud-storage-test")
    first = z.profile_root()
    assert first != cloud_profile and first.is_relative_to(z.folder)
    env = z.env()
    if os.name == "nt":
        assert env["USERPROFILE"] == str(first)
    assert os.environ.get("USERPROFILE") == original
    assert not z.enabled_environment()
    (first / ".zrok2").mkdir(parents=True, exist_ok=True)
    (first / ".zrok2" / "environment.json").write_text("{}")
    assert z.enabled_environment()
    z.save(True, "https://second-zrok.example", "public", "cloud-storage-test")
    assert z.profile_root() != first and not z.enabled_environment()
