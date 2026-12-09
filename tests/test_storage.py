import hashlib
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from fresh_storage.app import create_app
from fresh_storage.settings import Settings

PASSWORD = "A private password 123!"


class Mailbox:
    def __init__(self):
        self.messages = []

    def send(self, email, purpose, link):
        self.messages.append((email, purpose, link))

    def token(self):
        return urlsplit(self.messages[-1][2]).fragment.split("=", 1)[1]


@pytest.fixture
def server(tmp_path):
    mail = Mailbox()
    settings = Settings(tmp_path, minimum_free_bytes=0)
    app = create_app(settings, mail)
    return app, mail, settings


def account(app, mail, email):
    client = TestClient(app)
    assert client.post("/api/register", json={"email": email}).status_code == 200
    assert client.get("/api/files").status_code == 401
    response = client.post("/api/verify", json={"token": mail.token(), "password": PASSWORD})
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf"]
    return client


def upload(client, data=b"Hello cloud", name="hello.txt", parent=None):
    response = client.post(
        "/api/uploads",
        json={
            "name": name,
            "parent": parent,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        },
    )
    assert response.status_code == 200, response.text
    ident = response.json()["id"]
    split = len(data) // 2
    for offset, chunk in [(0, data[:split]), (split, data[split:])]:
        response = client.put(
            "/api/uploads/" + ident, content=chunk, headers={"Upload-Offset": str(offset)}
        )
        assert response.status_code == 200, response.text
    response = client.post("/api/uploads/" + ident + "/complete")
    assert response.status_code == 200, response.text
    return response.json()["entry"], ident


def test_accounts_upload_range_share_and_isolation(server):
    app, mail, _ = server
    alice = account(app, mail, "alice@example.com")
    bob = account(app, mail, "bob@example.com")
    anonymous = TestClient(app)
    folder = alice.post("/api/folders", json={"name": "Only Alice"}).json()["id"]
    payload = b"0123456789" * 10000
    entry, ident = upload(alice, payload, "video.bin", folder)
    assert alice.get(f"/api/files/{entry}/content").content == payload
    partial = alice.get(f"/api/files/{entry}/content", headers={"Range": "bytes=100-199"})
    assert partial.status_code == 206 and partial.content == payload[100:200]
    assert not bob.get("/api/files").json()["entries"]
    for route in [
        f"/api/files?parent={folder}",
        f"/api/files/{entry}/content",
        f"/api/uploads/{ident}",
    ]:
        assert bob.get(route).status_code == 404
    assert bob.delete("/api/files/" + folder).status_code == 404
    assert bob.patch("/api/files/" + entry, json={"name": "stolen"}).status_code == 404
    assert bob.post("/api/folders", json={"name": "intruder", "parent": folder}).status_code == 404
    assert bob.post("/api/files/" + entry + "/shares", json={"hours": 1}).status_code == 404
    assert anonymous.get(f"/api/files/{entry}/content").status_code == 401
    shared = alice.post(f"/api/files/{entry}/shares", json={"hours": 1}).json()
    token = shared["url"].split("/s/")[1]
    assert anonymous.get(f"/api/public/{token}/content").content == payload
    assert "owner" not in anonymous.get("/api/public/" + token).json()
    assert bob.delete("/api/shares/" + shared["id"]).status_code == 404
    assert alice.delete("/api/shares/" + shared["id"]).status_code == 200
    assert anonymous.get("/api/public/" + token).status_code == 404
    shared = alice.post(f"/api/files/{entry}/shares", json={"hours": 1}).json()
    with app.state.db.transaction() as db:
        db.execute("UPDATE shares SET expires=0 WHERE id=?", (shared["id"],))
    assert anonymous.get("/api/public/" + shared["url"].split("/s/")[1]).status_code == 404


def test_confirmation_reset_csrf_and_restart(server):
    app, mail, settings = server
    alice = account(app, mail, "alice@example.com")
    old_token = mail.token()
    assert (
        alice.post("/api/verify", json={"token": old_token, "password": PASSWORD}).status_code
        == 400
    )
    assert (
        alice.post("/api/folders", json={"name": "bad"}, headers={"X-CSRF-Token": ""}).status_code
        == 403
    )
    assert (
        alice.post(
            "/api/folders", json={"name": "bad"}, headers={"Origin": "https://evil.example"}
        ).status_code
        == 403
    )
    entry, _ = upload(alice)
    restarted = TestClient(create_app(settings, mail))
    restarted.cookies.update(alice.cookies)
    assert restarted.get("/api/me").status_code == 200
    assert restarted.get(f"/api/files/{entry}/content").content == b"Hello cloud"
    assert alice.post("/api/forgot", json={"email": "alice@example.com"}).status_code == 200
    token = mail.token()
    new_password = "This is another password!"
    response = alice.post("/api/reset", json={"token": token, "password": new_password})
    assert response.status_code == 200
    assert restarted.get("/api/me").status_code == 401
    assert (
        alice.post("/api/reset", json={"token": token, "password": new_password}).status_code == 400
    )
    assert (
        alice.post(
            "/api/login", json={"email": "alice@example.com", "password": PASSWORD}
        ).status_code
        == 401
    )
    assert (
        alice.post(
            "/api/login", json={"email": "alice@example.com", "password": new_password}
        ).status_code
        == 200
    )


def test_resume_integrity_paths_and_empty_files(server):
    app, mail, _ = server
    alice = account(app, mail, "alice@example.com")
    entry, _ = upload(alice, b"", "empty.txt")
    assert alice.get(f"/api/files/{entry}/content").content == b""
    for name in ["../bad", "a/b", "a\\b", "..", "a\r\nb"]:
        assert alice.post("/api/folders", json={"name": name}).status_code == 422
    entry, _ = upload(alice, b"<script>alert(1)</script>", "x.html")
    content = alice.get(f"/api/files/{entry}/content")
    assert content.headers["content-type"].startswith("text/plain")
    assert "sandbox" in content.headers["content-security-policy"]
    body = {"name": "resume.bin", "size": 6, "sha256": hashlib.sha256(b"abcdef").hexdigest()}
    item = alice.post("/api/uploads", json=body).json()
    url = "/api/uploads/" + item["id"]
    assert alice.post("/api/uploads", json=body).status_code == 409
    assert alice.put(url, content=b"abc", headers={"Upload-Offset": "0"}).json()["received"] == 3
    assert alice.put(url, content=b"abc", headers={"Upload-Offset": "0"}).status_code == 409
    assert alice.post(url + "/complete").status_code == 409
    # Simulate uncommitted bytes left by a crash: the next append truncates them.
    with app.state.files.stage(item["id"]).open("ab") as stream:
        stream.write(b"garbage")
    assert alice.put(url, content=b"def", headers={"Upload-Offset": "3"}).status_code == 200
    done = alice.post(url + "/complete").json()
    assert alice.get("/api/files/" + done["entry"] + "/content").content == b"abcdef"
    assert alice.post(url + "/complete").json()["entry"] == done["entry"]
    item = alice.post("/api/uploads", json={"name": "wrong", "size": 1, "sha256": "0" * 64}).json()
    url = "/api/uploads/" + item["id"]
    assert alice.put(url, content=b"x", headers={"Upload-Offset": "0"}).status_code == 200
    assert alice.post(url + "/complete").status_code == 422
    assert alice.delete(url).status_code == 200
    assert alice.get(url).status_code == 404


def test_capacity_and_body_limits(server):
    app, mail, _ = server
    alice = account(app, mail, "alice@example.com")
    assert (
        alice.post(
            "/api/uploads", json={"name": "too large", "size": 2**53 - 1, "sha256": "0" * 64}
        ).status_code
        == 507
    )
    assert alice.post("/api/register", content=b"x" * 17000).status_code == 413
    response = alice.post("/api/login", json={"email": "alice@example.com", "password": "short"})
    assert response.status_code == 422 and "short" not in response.text
    assert alice.get("/assets/../../data/.server/storage.sqlite3").status_code == 404
