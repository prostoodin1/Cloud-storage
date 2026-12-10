import asyncio
import errno
import hashlib
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request
from test_storage import PASSWORD, account, upload

from fresh_storage.app import create_app
from fresh_storage.files import Files


def pending(client, name="pending.txt", data=b"abcdef", parent=None):
    response = client.post(
        "/api/uploads",
        json={
            "name": name,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "parent": parent,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def test_delete_folder_cleans_unfinished_bytes(server):
    app, mail, _ = server
    client = account(app, mail, "delete@example.com")
    folder = client.post("/api/folders", json={"name": "folder"}).json()["id"]
    ident = pending(client, parent=folder)
    assert (
        client.put(
            "/api/uploads/" + ident, content=b"abc", headers={"Upload-Offset": "0"}
        ).status_code
        == 200
    )
    assert client.delete("/api/files/" + folder).status_code == 200
    assert not app.state.files.stage(ident).exists(), "Deleted folder left uploaded bytes on disk"


def test_reserved_upload_name_cannot_be_taken_by_folder_or_rename(server):
    app, mail, _ = server
    client = account(app, mail, "names@example.com")
    pending(client, name="reserved")
    assert client.post("/api/folders", json={"name": "reserved"}).status_code == 409
    folder = client.post("/api/folders", json={"name": "other"}).json()["id"]
    assert client.patch("/api/files/" + folder, json={"name": "reserved"}).status_code == 409


def test_missing_share_key_does_not_silently_replace_existing_key(server):
    app, mail, settings = server
    client = account(app, mail, "keys@example.com")
    entry, _ = upload(client)
    assert client.post("/api/files/" + entry + "/shares", json={"hours": 1}).status_code == 200
    (settings.directory / ".server" / "share.key").unlink()
    with pytest.raises(RuntimeError, match="key"):
        create_app(settings, mail)


def test_failed_commit_can_retry_completion_without_restart(server, monkeypatch):
    app, mail, _ = server
    client = account(app, mail, "commit@example.com")
    ident = pending(client)
    assert (
        client.put(
            "/api/uploads/" + ident, content=b"abcdef", headers={"Upload-Offset": "0"}
        ).status_code
        == 200
    )
    original = app.state.db.transaction

    @contextmanager
    def broken_commit():
        with original() as db:
            yield db
            raise sqlite3.OperationalError("injected commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(app.state.db, "transaction", broken_commit)
        try:
            client.post("/api/uploads/" + ident + "/complete")
        except sqlite3.OperationalError:
            pass
    assert app.state.files.stage(ident).exists(), "Failed commit stranded the only file copy"
    response = client.post("/api/uploads/" + ident + "/complete")
    assert response.status_code == 200, response.text
    assert client.get("/api/files/" + response.json()["entry"] + "/content").content == b"abcdef"


def test_password_reset_wins_over_login_already_verifying_old_password(server, monkeypatch):
    app, mail, _ = server
    client = account(app, mail, "race@example.com")
    client.post("/api/forgot", json={"email": "race@example.com"})
    reset_token = mail.token()
    accounts = app.state.accounts
    original = accounts.hasher.verify
    verifying, release = threading.Event(), threading.Event()

    def blocked_verify(self, encoded, password):
        verifying.set()
        assert release.wait(10)
        return original(encoded, password)

    monkeypatch.setattr(type(accounts.hasher), "verify", blocked_verify)

    async def scenario():
        request = Request(
            {"type": "http", "method": "POST", "headers": [], "client": ("127.0.0.1", 1234)}
        )
        task = asyncio.create_task(accounts.login("race@example.com", PASSWORD, True, request))
        assert await asyncio.to_thread(verifying.wait, 10)
        try:
            await accounts.reset(reset_token, "A completely new password!")
        finally:
            release.set()
        try:
            await task
        except HTTPException as error:
            assert error.status_code == 401
        else:
            pytest.fail("Old password minted a new session after password reset")

    asyncio.run(scenario())


def test_disk_fills_during_upload_rolls_back_and_can_resume(server, monkeypatch):
    app, mail, _ = server
    client = account(app, mail, "full@example.com")
    ident = pending(client)
    url = "/api/uploads/" + ident

    def full(_):
        raise OSError(errno.ENOSPC, "injected full disk")

    with monkeypatch.context() as patch:
        patch.setattr("fresh_storage.files.os.fsync", full)
        response = client.put(url, content=b"abc", headers={"Upload-Offset": "0"})
        assert response.status_code == 507, response.text
    assert client.get(url).json()["received"] == 0
    assert app.state.files.stage(ident).stat().st_size == 0
    assert client.put(url, content=b"abcdef", headers={"Upload-Offset": "0"}).status_code == 200
    assert client.post(url + "/complete").status_code == 200


def test_windows_busy_file_deletion_is_retried_durably(server, monkeypatch):
    app, mail, settings = server
    client = account(app, mail, "busy@example.com")
    entry, _ = upload(client)
    with app.state.db.connect() as db:
        owner = db.execute("SELECT owner FROM entries WHERE id=?", (entry,)).fetchone()[0]
    blob = app.state.files.blob(owner, entry)
    original = Path.unlink

    def busy(path, *args, **kwargs):
        if path == blob:
            raise PermissionError("injected open Windows handle")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", busy)
        assert client.delete("/api/files/" + entry).status_code == 200
    assert blob.exists()
    assert client.get("/api/files/" + entry + "/content").status_code == 404
    with app.state.db.connect() as db:
        assert db.execute("SELECT count(*) FROM garbage").fetchone()[0] == 1
    Files(app.state.db, settings).recover()
    assert not blob.exists()
    with app.state.db.connect() as db:
        assert db.execute("SELECT count(*) FROM garbage").fetchone()[0] == 0


def test_resume_after_rename_before_commit_crash(server):
    app, mail, settings = server
    client = account(app, mail, "rename-crash@example.com")
    ident = pending(client)
    assert (
        client.put(
            "/api/uploads/" + ident, content=b"abcdef", headers={"Upload-Offset": "0"}
        ).status_code
        == 200
    )
    with app.state.db.connect() as db:
        owner = db.execute("SELECT owner FROM uploads WHERE id=?", (ident,)).fetchone()[0]
    stage = app.state.files.stage(ident)
    stage.replace(app.state.files.blob(owner, ident))
    Files(app.state.db, settings).recover()
    assert stage.read_bytes() == b"abcdef"
    assert client.post("/api/uploads/" + ident + "/complete").status_code == 200


def test_quota_counts_pending_reservations_and_cancel_releases_them(server):
    app, mail, settings = server
    app.state.files.settings = replace(settings, quota_bytes=10)
    client = account(app, mail, "quota@example.com")
    ident = pending(client, data=b"123456")
    response = client.post("/api/uploads", json={"name": "second", "size": 5, "sha256": "0" * 64})
    assert response.status_code == 507
    assert client.delete("/api/uploads/" + ident).status_code == 200
    assert (
        client.post(
            "/api/uploads", json={"name": "second", "size": 5, "sha256": "0" * 64}
        ).status_code
        == 200
    )


def test_expired_uploads_release_space_without_deleting_finished_files(server):
    app, mail, _ = server
    client = account(app, mail, "expiry@example.com")
    entry, finished = upload(client)
    unfinished = pending(client)
    assert (
        client.put(
            "/api/uploads/" + unfinished, content=b"abc", headers={"Upload-Offset": "0"}
        ).status_code
        == 200
    )
    with app.state.db.transaction() as db:
        db.execute("UPDATE uploads SET expires=0 WHERE id IN (?,?)", (finished, unfinished))
    app.state.files.maintain()
    assert client.get("/api/uploads/" + unfinished).status_code == 404
    assert not app.state.files.stage(unfinished).exists()
    assert client.get("/api/files/" + entry + "/content").content == b"Hello cloud"


@pytest.mark.parametrize("committed", [False, True])
def test_chunk_commit_error_preserves_exact_acknowledged_prefix(server, monkeypatch, committed):
    app, mail, _ = server
    client = account(app, mail, "chunk-commit@example.com")
    ident = pending(client)
    original = app.state.db.transaction

    @contextmanager
    def failing_acknowledgement():
        with original() as db:
            yield db
            if not committed:
                raise sqlite3.OperationalError("injected before commit")
        raise sqlite3.OperationalError("injected after commit")

    with monkeypatch.context() as patch:
        patch.setattr(app.state.db, "transaction", failing_acknowledgement)
        assert (
            client.put(
                "/api/uploads/" + ident, content=b"abc", headers={"Upload-Offset": "0"}
            ).status_code
            == 503
        )
    expected = 3 if committed else 0
    assert client.get("/api/uploads/" + ident).json()["received"] == expected
    assert app.state.files.stage(ident).stat().st_size == expected
    assert (
        client.put(
            "/api/uploads/" + ident,
            content=b"abcdef"[expected:],
            headers={"Upload-Offset": str(expected)},
        ).status_code
        == 200
    )
    result = client.post("/api/uploads/" + ident + "/complete").json()
    assert client.get("/api/files/" + result["entry"] + "/content").content == b"abcdef"


def test_stalled_request_times_out_without_losing_resume_offset(server):
    app, mailbox, settings = server
    app = create_app(replace(settings, receive_timeout=0.03), mailbox)
    client = account(app, mailbox, "timeout@example.com")
    ident = pending(client)

    async def stalled_body():
        yield b"abc"
        await asyncio.sleep(10)
        yield b"def"

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            cookies=client.cookies,
            headers={"X-CSRF-Token": client.headers["X-CSRF-Token"]},
        ) as asynchronous:
            response = await asynchronous.put(
                "/api/uploads/" + ident, content=stalled_body(), headers={"Upload-Offset": "0"}
            )
            assert response.status_code == 408, response.text

    asyncio.run(scenario())
    assert client.get("/api/uploads/" + ident).json()["received"] == 0
    assert app.state.files.stage(ident).stat().st_size == 0
    assert (
        client.put(
            "/api/uploads/" + ident, content=b"abcdef", headers={"Upload-Offset": "0"}
        ).status_code
        == 200
    )
    assert client.post("/api/uploads/" + ident + "/complete").status_code == 200


def test_invalid_unicode_input_is_rejected_without_internal_error(server):
    app, mailbox, _ = server
    client = account(app, mailbox, "unicode@example.com")
    cases = [
        ("/api/folders", r'{"name":"\ud800"}'),
        ("/api/register", r'{"email":"\ud800@example.com"}'),
        ("/api/login", r'{"email":"unicode@example.com","password":"long-password-\ud800"}'),
    ]
    for path, body in cases:
        response = client.post(path, content=body, headers={"Content-Type": "application/json"})
        assert response.status_code == 422, (path, response.text)
