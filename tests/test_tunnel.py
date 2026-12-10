import json
import sys
from types import SimpleNamespace

import pytest

from fresh_storage.database import Database, now
from fresh_storage.manager import create_profile
from fresh_storage.profile import load_profile
from fresh_storage.tunnel import (
    HOST_FINGERPRINT,
    fingerprint,
    invalidate_sessions,
    registered_address,
    verified_host_lines,
)

KEY = "AAAAC3NzaC1lZDI1NTE5AAAAILVqOuSMnyeGDVO1lG6EaG5In/dXABCchhmHKkuRU2s9"


def test_host_key_is_pinned_and_unknown_hosts_fail_closed():
    line = "localhost.run ssh-ed25519 " + KEY
    assert fingerprint(KEY) == HOST_FINGERPRINT
    assert verified_host_lines("# comment\n" + line) == [line]
    for bad in [
        "",
        line.replace("localhost.run", "evil.example"),
        line[:-2] + "AA",
        "localhost.run ssh-ed25519 !!!",
    ]:
        with pytest.raises(RuntimeError):
            verified_host_lines(bad)


def test_provider_events_cannot_redirect_to_arbitrary_hosts():
    def event(address, port=80):
        return json.dumps(
            {"type": "run.localhost.tunnel.registered", "data": {"address": address, "port": port}}
        )

    assert registered_address(event("abc123.app.lhr.life")) == "https://abc123.app.lhr.life"
    for bad in [
        "https://abc.app.lhr.life",
        "abc.app.lhr.life.evil.com",
        "abc.app.lhr.life/path",
        "a@abc.app.lhr.life",
        "localhost",
        "127.0.0.1",
    ]:
        assert registered_address(event(bad)) is None
    assert registered_address(event("abc.app.lhr.life", 443)) is None
    assert registered_address("[]") is None
    assert registered_address("{") is None
    assert registered_address('{"type":"run.localhost.tunnel.registered","data":null}') is None


def test_rotating_domain_revokes_sessions_without_removing_accounts(tmp_path):
    config = tmp_path / "server.json"
    create_profile(
        config, "test", tmp_path / "state", [tmp_path / "disk"], 8895, "http://127.0.0.1:8895"
    )
    settings, *_ = load_profile(config)
    db = Database(settings.directory / ".server" / "storage.sqlite3")
    with db.transaction() as con:
        con.execute(
            "INSERT INTO users(id,email,password,verified,created) VALUES('u','a@example.com','unused',1,?)",
            (now(),),
        )
        con.execute(
            "INSERT INTO sessions(hash,user,csrf,expires) VALUES('old','u','csrf',?)",
            (now() + 3600,),
        )
    invalidate_sessions(settings)
    with db.connect() as con:
        assert con.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM users").fetchone()[0] == 1


@pytest.mark.parametrize("startup_error", [False, True])
def test_public_cli_uses_https_origin_and_closes_owned_tunnel(tmp_path, monkeypatch, startup_error):
    from fresh_storage import cli, tunnel
    from fresh_storage.tui import free_port

    config = tmp_path / "server.json"
    port = free_port()
    create_profile(
        config, "test", tmp_path / "state", [tmp_path / "disk"], port, f"http://127.0.0.1:{port}"
    )
    before = config.read_bytes()
    record = []

    class Relay:
        url = "https://test.app.lhr.life"

        def __init__(self, state, port):
            record.append("opened")

        def watch(self, server):
            record.append("watched")

        def close(self):
            record.append("closed")

    real_create = cli.create_app

    def create(settings, mailer):
        assert settings.origin == Relay.url and settings.secure_cookie
        if startup_error:
            raise RuntimeError("fixture startup failure")
        return real_create(settings, mailer)

    class Server:
        def __init__(self, config):
            self.config = config

        def run(self):
            assert isinstance(self.config.app.state.public_tunnel, Relay)
            record.append("served")

    monkeypatch.setattr(cli, "configured_mailer", lambda path: SimpleNamespace())
    monkeypatch.setattr(tunnel, "FreeTunnel", Relay)
    monkeypatch.setattr(cli, "create_app", create)
    monkeypatch.setattr(cli.uvicorn, "Server", Server)
    monkeypatch.setattr(sys, "argv", ["cloud-storage", "--config", str(config), "--publish-free"])
    assert cli.main() == (1 if startup_error else 0)
    assert record == (
        ["opened", "closed"] if startup_error else ["opened", "watched", "served", "closed"]
    )
    assert config.read_bytes() == before
