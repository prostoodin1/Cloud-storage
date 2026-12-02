import hashlib
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from cloud_storage.core.api import create_app
from cloud_storage.core.config import CoreConfig
from cloud_storage.core.tunnels import ZrokTunnelService
from cloud_storage.core.web import COOKIE


@pytest.fixture
def web(tmp_path):
    app = create_app(CoreConfig(data_directory=tmp_path, lan_enabled=True))
    with app.state.runtime.database.transaction() as connection:
        connection.execute("UPDATE storage_roots SET min_free_bytes = 0, max_fill_percent = 99")
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {app.state.runtime.secrets.manager_token}"}
        code = client.get("/v1/admin/dynamic-pairing-code", headers=headers).json()["code"]
        yield app, client, code


def pair(client, code):
    response = client.post(
        "/v1/web/pair", json={"code": code}, headers={"Origin": "http://testserver"}
    )
    assert response.status_code == 200, response.text
    assert "device_token" not in response.json()
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    return response.json(), {"Origin": "http://testserver", "X-CSRF-Token": response.json()["csrf"]}


def test_web_assets_and_anonymous_api(web):
    _, client, _ = web
    root = client.get("/")
    assert root.status_code == 200 and "text/html" in root.headers["content-type"]
    assert "Введите код подключения" in root.text
    assert "script-src 'self'" in root.headers["content-security-policy"]
    assert "Логин" in root.text and "Это доверенное устройство" in root.text
    for file in [
        "app.js", "app.css", "account.css", "share.js", "share.css",
        "app.webmanifest", "icon-192.png", "icon-512.png",
    ]:
        assert client.get("/web/assets/" + file).status_code == 200
    assert client.get("/web/assets/secret").status_code == 404
    assert client.get("/v1/spaces").status_code == 401
    assert client.get("/v1/admin/users").status_code == 401


def test_browser_files_csrf_logout_and_manager_boundary(web):
    _, client, code = web
    _, headers = pair(client, code)
    assert client.get("/v1/admin/users").status_code == 401
    space = client.get("/v1/spaces").json()[0]["id"]
    base = f"/v1/spaces/{space}"
    assert client.put(base + "/files/example.txt", content=b"hello").status_code == 403
    assert (
        client.put(base + "/files/example.txt", content=b"hello", headers=headers).status_code
        == 201
    )
    assert client.get(base + "/files/example.txt").content == b"hello"
    assert client.get(base + "/entries").json()[0]["name"] == "example.txt"
    assert (
        client.post(
            base + "/directories", json={"logical_path": "Folder"}, headers=headers
        ).status_code
        == 201
    )
    assert (
        client.post(
            base + "/moves",
            json={
                "source_path": "example.txt",
                "destination_path": "Folder/Renamed.txt",
                "kind": "file",
            },
            headers=headers,
        ).status_code
        == 200
    )
    assert client.delete(base + "/files/Folder/Renamed.txt", headers=headers).status_code == 200
    token = client.cookies.get(COOKIE)
    assert (
        client.post("/v1/web/logout", headers={"Origin": "https://attacker.invalid"}).status_code
        == 403
    )
    assert client.post("/v1/web/logout", headers=headers).status_code == 200
    client.cookies.set(COOKIE, token)
    assert client.get("/v1/spaces").status_code == 401


def test_browser_resumes_upload_and_checks_received_chunk(web):
    _, client, code = web
    _, headers = pair(client, code)
    space = client.get("/v1/spaces").json()[0]["id"]
    base = f"/v1/spaces/{space}"
    created = client.post(
        base + "/uploads",
        json={"logical_path": "resume.txt", "size_bytes": 10},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    url = "/v1/uploads/" + created.json()["id"]
    chunk_headers = {**headers, "Content-Type": "application/offset+octet-stream"}
    first = client.patch(url, content=b"hello", headers={**chunk_headers, "Upload-Offset": "0"})
    assert first.headers["Upload-Offset"] == "5"
    assert client.get(url).json()["received_bytes"] == 5
    assert client.get(url + "/chunk-digest?offset=0&length=5").json() == {
        "sha256": hashlib.sha256(b"hello").hexdigest()
    }
    assert client.get(url + "/chunk-digest?offset=1&length=5").status_code == 409
    second = client.patch(url, content=b"world", headers={**chunk_headers, "Upload-Offset": "5"})
    assert second.headers["Upload-Offset"] == "10"
    completed = client.post(url + "/complete", headers=headers)
    assert completed.status_code == 200, completed.text
    assert client.get(url + "/chunk-digest?offset=5&length=5").json() == {
        "sha256": hashlib.sha256(b"world").hexdigest()
    }
    assert client.get(base + "/files/resume.txt").content == b"helloworld"


def test_upload_status_waits_for_chunk_commit(web, monkeypatch):
    app, client, code = web
    _, headers = pair(client, code)
    session = client.get("/v1/web/session").json()
    assert session["max_upload_bytes"] == app.state.runtime.config.max_upload_bytes
    space = client.get("/v1/spaces").json()[0]["id"]
    created = client.post(
        f"/v1/spaces/{space}/uploads",
        headers=headers,
        json={"logical_path": "concurrent.bin", "size_bytes": 4},
    ).raise_for_status()
    url = f"/v1/uploads/{created.json()['id']}"
    chunk_headers = {
        **headers,
        "Content-Type": "application/offset+octet-stream",
        "Upload-Offset": "0",
    }
    writing, release = threading.Event(), threading.Event()
    polling, poll_finished = threading.Event(), threading.Event()
    original_fsync = os.fsync
    storage = app.state.runtime.storage
    original_status = storage.get_resumable_upload

    def pause_after_write(descriptor):
        original_fsync(descriptor)
        if os.fstat(descriptor).st_size == 4:
            writing.set()
            assert release.wait(5)

    def observe_status(upload_id, user_id):
        if writing.is_set():
            polling.set()
        try:
            return original_status(upload_id, user_id)
        finally:
            if polling.is_set():
                poll_finished.set()

    monkeypatch.setattr(os, "fsync", pause_after_write)
    monkeypatch.setattr(storage, "get_resumable_upload", observe_status)
    with ThreadPoolExecutor(max_workers=2) as pool:
        upload = pool.submit(client.patch, url, headers=chunk_headers, content=b"data")
        try:
            assert writing.wait(5)
            status = pool.submit(client.get, url)
            assert polling.wait(5)
            assert not poll_finished.wait(0.1)
        finally:
            release.set()
        assert upload.result(5).raise_for_status().headers["Upload-Offset"] == "4"
        assert status.result(5).raise_for_status().headers["Upload-Offset"] == "4"


def test_retry_discards_bytes_written_before_failed_chunk_commit(web, monkeypatch):
    _, client, code = web
    _, headers = pair(client, code)
    space = client.get("/v1/spaces").json()[0]["id"]
    base = f"/v1/spaces/{space}"
    created = client.post(
        base + "/uploads",
        headers=headers,
        json={"logical_path": "retry.bin", "size_bytes": 4},
    ).raise_for_status()
    url = f"/v1/uploads/{created.json()['id']}"
    chunk_headers = {
        **headers,
        "Content-Type": "application/offset+octet-stream",
        "Upload-Offset": "0",
    }

    def fail_sync(_descriptor):
        raise OSError("simulated failure before SQLite commit")

    with monkeypatch.context() as failed:
        failed.setattr(os, "fsync", fail_sync)
        assert client.patch(url, headers=chunk_headers, content=b"junk").status_code == 503
    assert client.get(url).raise_for_status().headers["Upload-Offset"] == "0"
    assert client.patch(url, headers=chunk_headers, content=b"data").raise_for_status().headers[
        "Upload-Offset"
    ] == "4"
    client.post(url + "/complete", headers=headers).raise_for_status()
    assert client.get(base + "/files/retry.bin").content == b"data"


def test_expired_browser_upload_counts_as_one_terminal_failure(web):
    app, client, code = web
    _, headers = pair(client, code)
    space = client.get("/v1/spaces").json()[0]["id"]
    base = f"/v1/spaces/{space}/uploads"
    first = client.post(base, json={"logical_path": "expired.txt", "size_bytes": 1}, headers=headers)
    second = client.post(base, json={"logical_path": "cancel.txt", "size_bytes": 1}, headers=headers)
    assert first.status_code == second.status_code == 201
    expired_id, cancelled_id = first.json()["id"], second.json()["id"]
    runtime = app.state.runtime
    with runtime.database.transaction() as db:
        db.execute("UPDATE upload_sessions SET expires_at='2000-01-01' WHERE id=?", (expired_id,))
    assert runtime.storage.cleanup_expired_uploads() == 1
    assert runtime.storage.cleanup_expired_uploads() == 0
    assert client.delete("/v1/uploads/" + cancelled_id, headers=headers).status_code == 200
    assert runtime.repository.traffic_summary("24h")["activity"] == {
        "completed": 0, "cancelled": 1, "failed": 1, "active": 0, "resumable": 0,
    }


def test_browser_creates_isolated_public_file_page(web):
    _, client, code = web
    _, headers = pair(client, code)
    space = client.get("/v1/spaces").json()[0]["id"]
    base = f"/v1/spaces/{space}"
    assert (
        client.put(
            base + "/files/private.txt", content=b"only this file", headers=headers
        ).status_code
        == 201
    )
    assert (
        client.put(
            base + "/files/hidden.txt", content=b"must stay hidden", headers=headers
        ).status_code
        == 201
    )
    created = client.post(
        "/v1/web/shares",
        headers=headers,
        json={"space_id": space, "logical_path": "private.txt", "kind": "file", "ttl_hours": 168},
    )
    assert created.status_code == 200, created.text
    share = created.json()
    assert share["page_url_path"].startswith("/s/csh_")
    page = client.get(share["page_url_path"])
    assert page.status_code == 200
    assert "только этот объект" in page.text
    overview = client.get(share["url_path"])
    assert overview.json()["name"] == "private.txt"
    assert "hidden.txt" not in page.text


def test_generated_account_can_change_login_password_and_enter_web(web):
    _, client, code = web
    paired = client.post(
        "/v1/pairing/redeem",
        json={"code": code, "device_name": "Ноутбук", "platform": "Windows"},
    )
    assert paired.status_code == 201, paired.text
    body = paired.json()
    username = body["initial_username"]
    password = body["initial_password"]
    assert username.startswith("user_")
    assert len(password) == 14 and password[4] == password[9] == "-"
    assert password.replace("-", "").isdigit()
    device = {"Authorization": f"Bearer {body['device_token']}"}
    assert client.get("/v1/account", headers=device).json()["username"] == username
    changed = client.patch(
        "/v1/account",
        headers=device,
        json={
            "current_password": password,
            "username": "my.cloud.login",
            "new_password": "my replacement password 2026",
        },
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["username"] == "my.cloud.login"
    origin = {"Origin": "http://testserver"}
    assert client.post(
        "/v1/web/login",
        headers=origin,
        json={"username": username, "password": password},
    ).status_code in {401, 403}
    login = client.post(
        "/v1/web/login",
        headers=origin,
        json={
            "username": "my.cloud.login",
            "password": "my replacement password 2026",
            "remember": True,
        },
    )
    assert login.status_code == 200, login.text
    assert "Max-Age=" in login.headers["set-cookie"]
    assert client.get("/v1/spaces").status_code == 200


def test_trusted_client_can_set_simple_password_without_reentering_old_one(web):
    _, client, code = web
    paired = client.post(
        "/v1/pairing/redeem",
        json={"code": code, "device_name": "Ноутбук", "platform": "Windows"},
    ).json()
    device = {"Authorization": f"Bearer {paired['device_token']}"}
    changed = client.patch(
        "/v1/account",
        headers=device,
        json={"username": "simple.login", "new_password": "1"},
    )
    assert changed.status_code == 200, changed.text
    login = client.post(
        "/v1/web/login",
        headers={"Origin": "http://testserver"},
        json={"username": "simple.login", "password": "1", "remember": False},
    )
    assert login.status_code == 200, login.text


def test_browser_login_without_remember_uses_session_cookie(web):
    _, client, code = web
    paired = client.post(
        "/v1/pairing/redeem",
        json={"code": code, "device_name": "ПК", "platform": "Windows"},
    ).json()
    response = client.post(
        "/v1/web/login",
        headers={"Origin": "http://testserver"},
        json={
            "username": paired["initial_username"],
            "password": paired["initial_password"],
            "remember": False,
        },
    )
    assert response.status_code == 200, response.text
    assert "Max-Age=" not in response.headers["set-cookie"]


def test_web_login_limits_password_guessing(web):
    _, client, _ = web
    origin = {"Origin": "http://testserver"}
    for _ in range(5):
        response = client.post(
            "/v1/web/login",
            headers=origin,
            json={"username": "target.user", "password": "1"},
        )
        assert response.status_code == 403
    blocked = client.post(
        "/v1/web/login",
        headers=origin,
        json={"username": "target.user", "password": "1"},
    )
    assert blocked.status_code == 429
    assert "5 минут" in blocked.json()["detail"]


@pytest.mark.parametrize("origin", [None, "null", "http://attacker.invalid", "https://testserver"])
def test_cross_origin_pairing_rejected(web, origin):
    _, client, code = web
    headers = {} if origin is None else {"Origin": origin}
    assert client.post("/v1/web/pair", json={"code": code}, headers=headers).status_code == 403


def test_invalid_code_and_cookie_rejected(web):
    _, client, code = web
    bad = code[:-10] + "invalid123"
    assert (
        client.post(
            "/v1/web/pair", json={"code": bad}, headers={"Origin": "http://testserver"}
        ).status_code
        == 422
    )
    client.cookies.set(COOKIE, "random-invalid-session")
    assert client.get("/v1/web/session").status_code == 401


@pytest.mark.parametrize("revocation", ["device", "user", "expired", "policy"])
def test_browser_access_can_be_revoked(web, revocation):
    app, client, code = web
    result, _ = pair(client, code)
    runtime = app.state.runtime
    with runtime.database.transaction() as connection:
        if revocation == "device":
            connection.execute(
                "UPDATE devices SET status='revoked' WHERE id=?", (result["device"]["id"],)
            )
        elif revocation == "user":
            connection.execute(
                "UPDATE users SET enabled=0 WHERE id=?", (result["device"]["user_id"],)
            )
        elif revocation == "expired":
            connection.execute("UPDATE web_sessions SET expires_at=?", (int(time.time()) - 1,))
    if revocation == "policy":
        runtime.control.update_settings({"browser_access": "nobody"})
    assert client.get("/v1/spaces").status_code in {401, 403}


def test_session_persists_restart_without_plaintext_token(web):
    app, client, code = web
    _, _ = pair(client, code)
    token = client.cookies.get(COOKIE)
    with app.state.runtime.database.connection() as connection:
        row = connection.execute("SELECT * FROM web_sessions").fetchone()
        assert token not in str(dict(row))
    restarted = create_app(app.state.runtime.config)
    with TestClient(restarted) as other:
        other.cookies.set(COOKIE, token)
        assert other.get("/v1/spaces").status_code == 200


def test_each_file_capability_is_enforced_for_cookies(web):
    app, client, code = web
    result, headers = pair(client, code)
    repo = app.state.runtime.repository
    space = repo.create_shared_space(
        name="Shared",
        quota_bytes=1024**3,
        primary_storage_root_id=None,
        fallback_storage_root_id=None,
    )
    user_id = result["device"]["user_id"]
    base = f"/v1/spaces/{space.id}"
    repo.set_space_member(
        space.id,
        user_id,
        {"read": True, "upload": True, "modify": True, "delete": True, "share": True},
    )
    assert (
        client.put(base + "/files/a.txt", content=b"original", headers=headers).status_code == 201
    )
    repo.set_space_member(space.id, user_id, {"read": True})
    assert client.get(base + "/files/a.txt").content == b"original"
    assert client.put(base + "/files/b.txt", content=b"denied", headers=headers).status_code == 403
    assert (
        client.post(
            base + "/directories", json={"logical_path": "denied"}, headers=headers
        ).status_code
        == 403
    )
    assert (
        client.post(
            base + "/moves",
            json={"source_path": "a.txt", "destination_path": "b.txt", "kind": "file"},
            headers=headers,
        ).status_code
        == 403
    )
    assert client.delete(base + "/files/a.txt", headers=headers).status_code == 403
    repo.set_space_member(space.id, user_id, {"read": False})
    assert client.get(base + "/files/a.txt").status_code == 404


def test_external_browser_cookie_secure_and_remote_pairing_switch(tmp_path, monkeypatch):
    monkeypatch.setattr(ZrokTunnelService, "start", lambda self: None)
    config = CoreConfig(
        data_directory=tmp_path, zrok_enabled=True, remote_pairing_enabled=True, zrok_port=18768
    )
    app = create_app(config)
    with TestClient(app, base_url="https://cloud.example:18768") as remote:
        tunnel = app.state.runtime.tunnels.providers["zrok"]
        tunnel._state, tunnel._public_url = "online", "https://cloud.example:18768"
        local = TestClient(app)
        manager_headers = {"Authorization": f"Bearer {app.state.runtime.secrets.manager_token}"}
        code = local.get("/v1/admin/dynamic-pairing-code", headers=manager_headers).json()["code"]
        response = remote.post(
            "/v1/web/pair", json={"code": code}, headers={"Origin": "https://cloud.example:18768"}
        )
        assert response.status_code == 200, response.text
        assert "Secure" in response.headers["set-cookie"]
        assert remote.get("/v1/spaces").status_code == 200
        assert remote.get("/v1/admin/users").status_code == 404
        app.state.runtime.config = replace(config, remote_pairing_enabled=False)
        assert (
            remote.post(
                "/v1/web/pair",
                json={"code": code},
                headers={"Origin": "https://cloud.example:18768"},
            ).status_code
            == 403
        )


def test_cloudflare_browser_accepts_only_configured_public_origin(tmp_path):
    config = CoreConfig(
        data_directory=tmp_path,
        lan_enabled=True,
        cloudflare_enabled=True,
        cloudflare_port=18769,
        cloudflare_public_url="https://storage.example.test",
        remote_pairing_enabled=True,
    )
    app = create_app(config)
    with TestClient(app, base_url="http://127.0.0.1:18769") as tunnel:
        provider = app.state.runtime.tunnels.providers["cloudflare"]
        provider._state = "online"
        provider._public_url = config.cloudflare_public_url
        local = TestClient(app, base_url="http://127.0.0.1:8765")
        manager_headers = {"Authorization": f"Bearer {app.state.runtime.secrets.manager_token}"}
        code = local.get("/v1/admin/dynamic-pairing-code", headers=manager_headers).json()["code"]
        paired = tunnel.post(
            "/v1/pairing/redeem",
            json={"code": code, "device_name": "ПК", "platform": "Windows"},
        ).json()
        valid = tunnel.post(
            "/v1/web/login",
            headers={"Origin": "https://storage.example.test"},
            json={
                "username": paired["initial_username"],
                "password": paired["initial_password"],
            },
        )
        assert valid.status_code == 200, valid.text
        assert "Secure" in valid.headers["set-cookie"]
        assert tunnel.get("/web/assets/app.webmanifest").status_code == 200
        assert tunnel.get("/v1/uploads/test/chunk-digest?offset=0&length=1").status_code == 401
        rejected = tunnel.post(
            "/v1/web/login",
            headers={"Origin": "https://attacker.invalid"},
            json={
                "username": paired["initial_username"],
                "password": paired["initial_password"],
            },
        )
        assert rejected.status_code == 403
