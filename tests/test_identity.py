import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from cloud_storage.identity.app import IdentityConfig, create_app
from cloud_storage.identity.crypto import SigningKey, b64, totp, verify_ticket
from cloud_storage.identity.store import Store, now

ORIGIN = "https://identity.example"
PASSWORD = "test-password-private-pilot"


@pytest.fixture
def authority(tmp_path):
    mail = []
    config = IdentityConfig(
        tmp_path / "identity",
        ORIGIN,
        frozenset({"owner@example.com", "friend@example.com", "other@example.com"}),
        lambda *args: mail.append(args),
        lambda value, ip, action: value == "test-only-captcha",
        "test-only-public-key",
        frozenset({"https://storage.example"}),
    )
    app = create_app(config)
    app.state.storage_key = SigningKey(tmp_path / "storage-pair.pem")
    config.enrollment_key = lambda origin: app.state.storage_key.public
    return app, mail


def registered(authority, email="owner@example.com"):
    app, mail = authority
    client = TestClient(app, base_url=ORIGIN)
    response = client.post(
        "/v2/accounts",
        json={
            "email": email,
            "password": PASSWORD,
            "name": "Test",
            "captcha_token": "test-only-captcha",
        },
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 202, response.text
    value = parse_qs(urlsplit(mail[-1][2]).fragment)["token"][0]
    verified = client.post("/v2/accounts/verify", json={"token": value})
    assert verified.status_code == 200
    me = client.get("/v2/me").json()
    client.headers.update({"Origin": ORIGIN, "X-CSRF-Token": me["csrf"]})
    return client, me


def owner(authority):
    client, me = registered(authority)
    secret = client.post("/v2/mfa/setup", json={"password": PASSWORD}).json()["secret"]
    response = client.post("/v2/mfa/confirm", json={"code": totp(secret, now() // 30)})
    assert response.status_code == 200, response.text
    proof = authority[0].state.storage_key.sign(
        {
            "purpose": "server-enrollment",
            "sub": me["id"],
            "origin": "https://storage.example",
            "iat": now(),
        }
    )
    result = client.post(
        "/v2/servers",
        json={"name": "Home", "origin": "https://storage.example", "quota_gib": 10, "proof": proof},
    )
    assert result.status_code == 201, result.text
    server = result.json()
    client.post(
        "/v2/servers/" + server["id"] + "/heartbeat",
        headers={"Authorization": "Bearer " + server["server_secret"]},
        json={"ready": True},
    )
    return client, me, server


def test_registration_confirmation_csrf_captcha_and_private_pilot(authority):
    app, mail = authority
    client = TestClient(app, base_url=ORIGIN)
    body = {
        "email": "owner@example.com",
        "password": PASSWORD,
        "name": "Owner",
        "captcha_token": "",
    }
    assert client.post("/v2/accounts", json=body).status_code == 403
    assert not mail
    assert (
        client.post(
            "/v2/accounts",
            json={**body, "captcha_token": "test-only-captcha", "email": "unlisted@example.com"},
        ).status_code
        == 403
    )
    client, me = registered(authority)
    assert "password" not in me
    assert client.post("/v2/mfa/setup", headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert (
        client.post("/v2/mfa/setup", headers={"Origin": "https://evil.example"}).status_code == 403
    )
    assert client.post("/v2/accounts", content=b"x" * 17000).status_code == 413
    assert client.get("/v2/me").headers["Cache-Control"] == "no-store"


def test_invitation_identity_binding_one_use_offline_and_revocation(authority):
    client, me, server = owner(authority)
    sid = server["id"]
    invite = client.post(
        "/v2/servers/" + sid + "/invitations",
        json={"email": "friend@example.com", "quota_gib": 3, "permission": "read"},
    ).json()["invitation"]
    friend, friend_me = registered(authority, "friend@example.com")
    other, _ = registered(authority, "other@example.com")
    assert other.get("/v2/invitations/" + invite).status_code == 404
    assert friend.get("/v2/invitations/" + invite).status_code == 200
    with authority[0].state.store.db() as db:
        db.execute("UPDATE servers SET last_seen=0")
    assert friend.post("/v2/invitations/" + invite + "/accept").status_code == 409
    client.post(
        "/v2/servers/" + sid + "/heartbeat",
        headers={"Authorization": "Bearer " + server["server_secret"]},
        json={"ready": True},
    )
    assert friend.post("/v2/invitations/" + invite + "/accept").status_code == 200
    assert friend.post("/v2/invitations/" + invite + "/accept").status_code == 404
    ticket = friend.post("/v2/servers/" + sid + "/ticket").json()["ticket"]
    claims = verify_ticket(ticket, server["public_key"], ORIGIN, sid, now())
    assert (
        claims["sub"] == friend_me["id"]
        and claims["quota"] == 3 * 1024**3
        and claims["permission"] == "read"
    )
    with pytest.raises(ValueError):
        verify_ticket(ticket, server["public_key"], ORIGIN, "different-server", now())
    assert other.post("/v2/servers/" + sid + "/ticket").status_code == 403
    assert friend.delete("/v2/servers/" + sid + "/members/" + me["id"]).status_code == 403
    assert client.delete("/v2/servers/" + sid + "/members/" + friend_me["id"]).status_code == 200
    assert friend.post("/v2/servers/" + sid + "/ticket").status_code == 403


def test_pkce_refresh_rotation_and_session_revocation(authority):
    client, me = registered(authority)
    verifier = "a" * 43
    body = {
        "client_id": "windows",
        "redirect_uri": "http://127.0.0.1:49123/callback",
        "state": "s" * 32,
        "code_challenge": b64(hashlib.sha256(verifier.encode()).digest()),
    }
    assert (
        client.post(
            "/v2/oauth/authorize", json={**body, "redirect_uri": "https://evil.example/callback"}
        ).status_code
        == 400
    )
    approved = client.post("/v2/oauth/authorize", json=body)
    assert approved.status_code == 200, approved.text
    code = parse_qs(urlsplit(approved.json()["redirect"]).query)["code"][0]
    exchange = {
        "grant_type": "authorization_code",
        "client_id": "windows",
        "redirect_uri": body["redirect_uri"],
        "code": code,
        "code_verifier": verifier,
    }
    assert (
        client.post("/v2/oauth/token", json={**exchange, "code_verifier": "b" * 43}).status_code
        == 400
    )
    response = client.post("/v2/oauth/token", json=exchange)
    assert response.status_code == 200, response.text
    assert client.post("/v2/oauth/token", json=exchange).status_code == 400
    first = response.json()
    headers = {"Authorization": "Bearer " + first["access_token"]}
    assert client.get("/v2/me", headers=headers).json()["id"] == me["id"]
    second = client.post(
        "/v2/oauth/token",
        json={"grant_type": "refresh_token", "refresh_token": first["refresh_token"]},
    ).json()
    assert client.get("/v2/me", headers=headers).status_code == 401
    assert (
        client.post(
            "/v2/oauth/token",
            json={"grant_type": "refresh_token", "refresh_token": first["refresh_token"]},
        ).status_code
        == 401
    )
    sessions = client.get("/v2/sessions").json()["sessions"]
    native = next(row for row in sessions if row["kind"] == "access")
    provider = client.post(
        "/v2/oauth/provider-session", headers={"Authorization": "Bearer " + second["access_token"]}
    )
    assert provider.status_code == 200, provider.text
    assert client.delete("/v2/sessions/" + native["id"]).status_code == 200
    assert (
        client.post(
            "/v2/oauth/token",
            json={"grant_type": "refresh_token", "refresh_token": provider.json()["refresh_token"]},
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/v2/me", headers={"Authorization": "Bearer " + second["access_token"]}
        ).status_code
        == 401
    )


def test_password_reset_revokes_sessions_and_restorable_backup(authority, tmp_path):
    client, me = registered(authority)
    assert (
        client.post(
            "/v2/accounts/recovery",
            json={"email": me["email"], "captcha_token": "test-only-captcha"},
        ).status_code
        == 200
    )
    value = parse_qs(urlsplit(authority[1][-1][2]).fragment)["token"][0]
    assert (
        client.post(
            "/v2/accounts/reset", json={"token": value, "password": "replacement-password-test"}
        ).status_code
        == 200
    )
    assert client.get("/v2/me").status_code == 401
    assert (
        client.post("/v2/accounts/reset", json={"token": value, "password": PASSWORD}).status_code
        == 400
    )
    backup = tmp_path / "backup.sqlite3"
    authority[0].state.store.backup(backup)
    restored = Store(backup)
    with restored.db() as db:
        assert db.execute("SELECT email FROM accounts").fetchone()[0] == me["email"]
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0


def test_real_storage_round_trip_ticket_scope_read_only_and_revocation(authority, tmp_path):
    from cloud_storage.core.api import create_app as storage_app
    from cloud_storage.core.config import CoreConfig
    from cloud_storage.identity.store import token

    _, _, server = owner(authority)
    core = storage_app(CoreConfig(data_directory=tmp_path / "storage"))
    bridge = core.state.identity_bridge
    bridge.issuer = ORIGIN
    bridge.server = server["id"]
    bridge.public = server["public_key"]
    bridge.secret = server["server_secret"]
    # No external network in this integration test; signed ticket validation,
    # actual Core authorization/storage and real SQLite/filesystem are exercised.
    bridge.last_sync = 10**30
    client = TestClient(core)

    def ticket(subject, permission="write", aud=None, expiry=None):
        return "csi_" + authority[0].state.signing.sign(
            {
                "iss": ORIGIN,
                "aud": aud or server["id"],
                "sub": subject,
                "purpose": "storage-session",
                "iat": now(),
                "exp": expiry or now() + 900,
                "jti": token(),
                "quota": 3 * 1024**3,
                "permission": permission,
                "membership_version": 0,
            }
        )

    headers = {"Authorization": "Bearer " + ticket("one")}
    spaces = client.get("/v1/spaces", headers=headers)
    assert spaces.status_code == 200, spaces.text
    space = spaces.json()[0]
    with core.state.runtime.database.transaction() as db:
        db.execute(
            "UPDATE storage_roots SET max_fill_percent=99,min_free_bytes=0 WHERE id='default'"
        )
    path = "/v1/spaces/" + space["id"] + "/files/round-trip.bin"
    payload = b"identity-real-storage" * 65536
    sent = client.put(path, headers=headers, content=payload)
    assert sent.status_code == 201, sent.text
    assert sent.json()["sha256"] == hashlib.sha256(payload).hexdigest()
    assert client.get(path, headers=headers).content == payload
    assert client.get(path, headers={"Authorization": "Bearer " + ticket("two")}).status_code == 404
    assert (
        client.put(
            path, headers={"Authorization": "Bearer " + ticket("one", "read")}, content=b"overwrite"
        ).status_code
        == 403
    )
    assert (
        client.get(
            path, headers={"Authorization": "Bearer " + ticket("one", aud="wrong")}
        ).status_code
        == 401
    )
    assert (
        client.get(
            path, headers={"Authorization": "Bearer " + ticket("one", expiry=now() - 1)}
        ).status_code
        == 401
    )
    with core.state.runtime.database.transaction() as db:
        db.execute("INSERT INTO identity_members VALUES('one',?,'write',0,1)", (3 * 1024**3,))
    assert client.get(path, headers=headers).status_code == 403


def test_local_account_link_preserves_identity_and_existing_files(authority, tmp_path, monkeypatch):
    from fastapi import HTTPException

    from cloud_storage.core.api import create_app as storage_app
    from cloud_storage.core.config import CoreConfig

    center, account, server = owner(authority)
    core = storage_app(CoreConfig(data_directory=tmp_path / "legacy"))
    repository = core.state.runtime.repository
    user, space = repository.create_user("legacy", "Existing", 5 * 1024**3, password=PASSWORD)
    bridge = core.state.identity_bridge
    bridge.issuer = ORIGIN
    bridge.server = server["id"]
    bridge.public = server["public_key"]
    bridge.secret = server["server_secret"]
    bridge.last_sync = 10**30

    def report(subject, local_user, quota):
        response = center.post(
            "/v2/servers/" + server["id"] + "/migrations",
            headers={"Authorization": "Bearer " + server["server_secret"]},
            json={"account": subject, "local_user": local_user, "quota_bytes": quota},
        )
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(bridge, "report_migration", report)
    client = TestClient(core)
    signed_in = client.post(
        "/v1/auth/sign-in", json={"username": "legacy", "password": PASSWORD}
    ).json()
    old_headers = {"Authorization": "Bearer " + signed_in["device_token"]}
    with core.state.runtime.database.transaction() as db:
        db.execute(
            "UPDATE storage_roots SET max_fill_percent=99,min_free_bytes=0 WHERE id='default'"
        )
    route = "/v1/spaces/" + space.id + "/files/preserved.txt"
    assert client.put(route, headers=old_headers, content=b"existing-user-data").status_code == 201
    assert bridge.link_legacy(account["id"], "legacy", PASSWORD) == user.id
    assert bridge.link_legacy(account["id"], "legacy", PASSWORD) == user.id
    with core.state.runtime.database.connection() as db:
        assert (
            db.execute(
                "SELECT user_id FROM identity_accounts WHERE subject=?", (account["id"],)
            ).fetchone()[0]
            == user.id
        )
        assert (
            db.execute("SELECT id FROM spaces WHERE owner_user_id=?", (user.id,)).fetchone()[0]
            == space.id
        )
    grant = center.post("/v2/servers/" + server["id"] + "/ticket").json()
    assert (
        client.get(route, headers={"Authorization": "Bearer csi_" + grant["ticket"]}).content
        == b"existing-user-data"
    )
    assert repository.get_user(user.id).quota_bytes == 5 * 1024**3
    with pytest.raises(HTTPException):
        bridge.link_legacy("different-subject", "legacy", PASSWORD)
    updated = center.patch(
        "/v2/servers/" + server["id"] + "/members/" + account["id"],
        json={"email": account["email"], "quota_gib": 2, "permission": "write"},
    )
    assert updated.status_code == 200
    bridge.link_legacy(account["id"], "legacy", PASSWORD)
    grant = center.post("/v2/servers/" + server["id"] + "/ticket").json()
    assert (
        client.get(route, headers={"Authorization": "Bearer csi_" + grant["ticket"]}).content
        == b"existing-user-data"
    )
    assert repository.get_user(user.id).quota_bytes == 2 * 1024**3


def test_email_change_keeps_account_id_and_revokes_old_sessions(authority):
    client, me = registered(authority)
    assert (
        client.post(
            "/v2/accounts/email", json={"email": "friend@example.com", "password": "wrong"}
        ).status_code
        == 403
    )
    response = client.post(
        "/v2/accounts/email", json={"email": "friend@example.com", "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    value = parse_qs(urlsplit(authority[1][-1][2]).fragment)["token"][0]
    assert client.post("/v2/accounts/email/confirm", json={"token": value}).status_code == 200
    assert client.get("/v2/me").status_code == 401
    logged = client.post(
        "/v2/sessions",
        json={
            "email": "friend@example.com",
            "password": PASSWORD,
            "captcha_token": "test-only-captcha",
        },
    )
    assert logged.status_code == 200, logged.text
    current = client.get("/v2/me").json()
    assert current["id"] == me["id"] and current["email"] == "friend@example.com"


def test_pending_registration_invalidates_old_confirmation_and_carries_context(authority):
    app, mail = authority
    client = TestClient(app, base_url=ORIGIN)
    body = {
        "email": "owner@example.com",
        "password": PASSWORD,
        "name": "Owner",
        "captcha_token": "test-only-captcha",
        "context": "invite=test-invitation",
    }
    assert client.post("/v2/accounts", json=body).status_code == 202
    old = parse_qs(urlsplit(mail[-1][2]).fragment)["token"][0]
    assert (
        client.post(
            "/v2/accounts", json={**body, "password": "a-different-owner-password"}
        ).status_code
        == 202
    )
    new = parse_qs(urlsplit(mail[-1][2]).fragment)["token"][0]
    assert client.post("/v2/accounts/verify", json={"token": old}).status_code == 400
    confirmed = client.post("/v2/accounts/verify", json={"token": new})
    assert confirmed.status_code == 200
    assert confirmed.json()["context"] == "invite=test-invitation"


def test_email_budget_is_not_reset_by_short_login_limit_windows(authority, monkeypatch):
    import cloud_storage.identity.store as module

    clock = [1000]
    monkeypatch.setattr(module, "now", lambda: clock[0])
    store = authority[0].state.store
    assert store.limit("mail-budget", 1, 86400)
    clock[0] += 400
    assert store.limit("login-budget", 10, 300)
    assert not store.limit("mail-budget", 1, 86400)
    clock[0] += 86400
    assert store.limit("mail-budget", 1, 86400)


def test_lost_authenticator_can_be_replaced_with_a_one_use_recovery_code(authority):
    client, _ = registered(authority)
    setup = client.post("/v2/mfa/setup", json={"password": PASSWORD}).json()
    confirmed = client.post("/v2/mfa/confirm", json={"code": totp(setup["secret"], now() // 30)})
    assert confirmed.status_code == 200
    recovery = confirmed.json()["recovery_codes"][0]
    assert client.post("/v2/mfa/setup", json={"password": PASSWORD}).status_code == 403
    replacement = client.post("/v2/mfa/setup", json={"password": PASSWORD, "otp": recovery})
    assert replacement.status_code == 200, replacement.text
    second = client.post(
        "/v2/mfa/confirm", json={"code": totp(replacement.json()["secret"], now() // 30)}
    )
    assert second.status_code == 200, second.text
    with authority[0].state.store.db() as db:
        assert db.execute("SELECT count(*) FROM recovery").fetchone()[0] == 10


def test_local_owner_setup_requires_one_use_email_proof_and_own_password(authority):
    from cloud_storage.identity.bootstrap import invite_owner

    app, mail = authority
    assert invite_owner(app, "owner@example.com")
    value = parse_qs(urlsplit(mail[-1][2]).fragment)["token"][0]
    client = TestClient(app, base_url=ORIGIN)
    assert (
        client.post(
            "/v2/accounts/bootstrap", json={"token": "wrong", "password": PASSWORD}
        ).status_code
        == 400
    )
    response = client.post("/v2/accounts/bootstrap", json={"token": value, "password": PASSWORD})
    assert response.status_code == 200, response.text
    assert client.get("/v2/me").json()["email"] == "owner@example.com"
    assert (
        client.post(
            "/v2/accounts/bootstrap", json={"token": value, "password": PASSWORD}
        ).status_code
        == 400
    )
    assert not invite_owner(app, "owner@example.com")
    with pytest.raises(ValueError):
        invite_owner(app, "unlisted@example.com")


def test_windows_browser_callback_and_protected_refresh_survive_restart(
    authority, tmp_path, monkeypatch
):
    import http.client
    import threading

    import cloud_storage.client.identity as desktop

    browser, _ = registered(authority)
    native = TestClient(authority[0], base_url=ORIGIN)
    callback_status = []
    failures = []

    class Connection:
        def __init__(self, *args, **kwargs):
            self.response = None

        def request(self, method, path, body=None, headers=None):
            self.response = native.request(method, path, content=body, headers=headers)

        def getresponse(self):
            return self

        @property
        def status(self):
            return self.response.status_code

        def read(self, *args):
            return self.response.content

        def close(self):
            pass

    monkeypatch.setattr(desktop.http.client, "HTTPSConnection", Connection)

    def open_browser(url):
        params = {key: value[0] for key, value in parse_qs(urlsplit(url).fragment).items()}

        def complete():
            try:
                approved = browser.post("/v2/oauth/authorize", json=params)
                assert approved.status_code == 200
                target = urlsplit(approved.json()["redirect"])
                connection = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
                connection.request("GET", "/callback?state=wrong&code=stolen")
                response = connection.getresponse()
                callback_status.append(response.status)
                response.read()
                connection.close()
                connection = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
                connection.request("GET", target.path + "?" + target.query)
                response = connection.getresponse()
                callback_status.append(response.status)
                response.read()
                connection.close()
            except BaseException as error:
                failures.append(error)

        threading.Thread(target=complete, daemon=True).start()

    monkeypatch.setattr(desktop.webbrowser, "open", open_browser)
    client = desktop.IdentityClient(tmp_path, origin=ORIGIN)
    assert client.login() == []
    assert not failures, failures
    assert callback_status == [400, 200]
    first = client.vault.load()
    assert first.startswith("cir_")
    restarted = desktop.IdentityClient(tmp_path, origin=ORIGIN)
    assert restarted.request("/v2/me")["email"] == "owner@example.com"
    assert restarted.vault.load() != first
