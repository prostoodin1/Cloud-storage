from dataclasses import replace
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient
from test_storage import PASSWORD, account

from fresh_storage.app import create_app
from fresh_storage.control import LocalControl


def test_closed_server_verifies_email_but_requires_owner_approval(server):
    _, mail, settings = server
    app = create_app(replace(settings, access_mode="closed"), mail)
    client = TestClient(app)
    assert client.post("/api/register", json={"email": "pending@example.com"}).status_code == 200
    result = client.post("/api/verify", json={"token": mail.token(), "password": PASSWORD})
    assert result.status_code == 200 and result.json()["pending"]
    assert "set-cookie" not in result.headers
    assert client.get("/api/files").status_code == 401
    login = {"email": "pending@example.com", "password": PASSWORD}
    assert client.post("/api/login", json=login).status_code == 403
    control = LocalControl(app, SimpleNamespace(should_exit=False, started=True), settings)
    try:
        pending = control.snapshot()["users"][0]
        assert pending["verified"] and not pending["approved"]
        url = f"http://127.0.0.1:{control.http.server_port}/user"
        assert httpx.post(url, json={"id": pending["id"], "enabled": True}).status_code == 403
        result = httpx.post(
            url,
            json={"id": pending["id"], "enabled": True},
            headers={"Authorization": "Bearer " + control.token},
        )
        assert result.status_code == 200
    finally:
        control.close()
    assert client.post("/api/login", json=login).status_code == 200
    assert client.get("/api/files").status_code == 200


def test_opening_server_does_not_silently_approve_pending_requests(server):
    _, mail, settings = server
    app = create_app(replace(settings, access_mode="closed"), mail)
    client = TestClient(app)
    client.post("/api/register", json={"email": "waiting@example.com"})
    client.post("/api/verify", json={"token": mail.token(), "password": PASSWORD})
    app.state.accounts.settings = settings
    assert (
        client.post(
            "/api/login", json={"email": "waiting@example.com", "password": PASSWORD}
        ).status_code
        == 403
    )


def test_closing_server_keeps_existing_access_and_isolates_new_requests(server):
    app, mail, settings = server
    existing = account(app, mail, "existing@example.com")
    app.state.accounts.settings = replace(settings, access_mode="closed")
    assert existing.get("/api/files").status_code == 200
    other = TestClient(app)
    other.post("/api/register", json={"email": "new@example.com"})
    result = other.post("/api/verify", json={"token": mail.token(), "password": PASSWORD})
    assert result.json()["pending"]
    assert existing.get("/api/files").status_code == 200


def test_mode_persists_in_profile_and_pending_badge(tmp_path):
    from fresh_storage.manager import ServerController, create_profile
    from fresh_storage.tui import attention_reasons

    config = tmp_path / "server.json"
    create_profile(
        config, "Test", tmp_path / "state", [tmp_path / "files"], 8800, "http://127.0.0.1:8800"
    )
    controller = ServerController(config)
    controller.save_access("http://127.0.0.1:8800", True, None, access_mode="closed")
    assert ServerController(config).profile()[0].access_mode == "closed"
    assert "access" in attention_reasons(
        {"users": [{"verified": True, "enabled": True, "approved": False}]}
    )
    assert "access" not in attention_reasons(
        {"users": [{"verified": True, "enabled": True, "approved": True}]}
    )
