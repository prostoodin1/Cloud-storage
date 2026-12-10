from dataclasses import replace

from fastapi.testclient import TestClient
from test_storage import PASSWORD, account

from fresh_storage.accounts import digest
from fresh_storage.app import create_app


def test_email_failure_is_recoverable_without_bypass_or_secret_leak(server, monkeypatch, caplog):
    app, mailbox, _ = server
    client = TestClient(app)
    original = mailbox.send

    def broken(*args):
        raise RuntimeError("secret SMTP diagnostic MUST NOT appear")

    with monkeypatch.context() as patch:
        patch.setattr(mailbox, "send", broken)
        response = client.post("/api/register", json={"email": "mail@example.com"})
        assert response.status_code == 503
        assert "secret SMTP" not in response.text and "secret SMTP" not in caplog.text
        assert client.get("/api/files").status_code == 401
    assert mailbox.send == original
    assert client.post("/api/resend", json={"email": "mail@example.com"}).status_code == 200
    token = mailbox.token()
    response = client.post("/api/verify", json={"token": token, "password": PASSWORD})
    assert response.status_code == 200
    assert client.get("/api/files").status_code == 200


def test_email_proof_expiry_cookie_flags_disabled_user_and_logout(server):
    app, mailbox, _ = server
    client = TestClient(app)
    assert client.post("/api/register", json={"email": "expiry@example.com"}).status_code == 200
    token = mailbox.token()
    with app.state.db.transaction() as db:
        db.execute("UPDATE actions SET expires=0 WHERE hash=?", (digest(token),))
    assert (
        client.post("/api/verify", json={"token": token, "password": PASSWORD}).status_code == 400
    )
    assert client.get("/api/me").status_code == 401
    assert client.post("/api/resend", json={"email": "expiry@example.com"}).status_code == 200
    token = mailbox.token()
    response = client.post("/api/verify", json={"token": token, "password": PASSWORD})
    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=" in cookie
    client.headers["X-CSRF-Token"] = response.json()["csrf"]
    copy = TestClient(app)
    copy.cookies.update(client.cookies)
    assert client.post("/api/logout").status_code == 200
    assert copy.get("/api/me").status_code == 401
    response = client.post(
        "/api/login", json={"email": "expiry@example.com", "password": PASSWORD, "remember": False}
    )
    assert response.status_code == 200 and "max-age=" not in response.headers["set-cookie"].lower()
    with app.state.db.transaction() as db:
        db.execute("UPDATE users SET enabled=0 WHERE email='expiry@example.com'")
    assert client.get("/api/files").status_code == 401
    assert (
        client.post(
            "/api/login", json={"email": "expiry@example.com", "password": PASSWORD}
        ).status_code
        == 401
    )


def test_closed_registration_and_https_cookie(server):
    _, mailbox, settings = server
    app = create_app(replace(settings, signup=False, public_url="https://testserver"), mailbox)
    client = TestClient(app, base_url="https://testserver")
    assert client.post("/api/register", json={"email": "closed@example.com"}).status_code == 403
    app.state.accounts.settings = replace(app.state.accounts.settings, signup=True)
    client = account(app, mailbox, "secure@example.com")
    response = client.post("/api/login", json={"email": "secure@example.com", "password": PASSWORD})
    assert response.status_code == 200 and "secure" in response.headers["set-cookie"].lower()


def test_login_rate_limit_and_unknown_reset_do_not_create_accounts(server):
    app, mailbox, _ = server
    client = TestClient(app)
    count = len(mailbox.messages)
    assert client.post("/api/forgot", json={"email": "unknown@example.com"}).status_code == 200
    assert len(mailbox.messages) == count
    for _ in range(10):
        assert (
            client.post(
                "/api/login", json={"email": "unknown@example.com", "password": PASSWORD}
            ).status_code
            == 401
        )
    assert (
        client.post(
            "/api/login", json={"email": "unknown@example.com", "password": PASSWORD}
        ).status_code
        == 429
    )
