import asyncio
import errno
import sqlite3
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr, field_validator
from starlette.requests import ClientDisconnect

from . import __version__
from .accounts import Accounts
from .database import Database, opaque
from .files import Files
from .http import SecurityMiddleware
from .storage import checked_directory
from .volumes import VolumeError


class PasswordBody(BaseModel):
    password: SecretStr = Field(min_length=12, max_length=128)

    @field_validator("password")
    @classmethod
    def unicode_password(cls, value):
        try:
            value.get_secret_value().encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Некорректный символ в пароле") from None
        return value


class Credentials(PasswordBody):
    email: str = Field(max_length=254)
    remember: bool = True


class Email(BaseModel):
    email: str = Field(max_length=254)


class Token(BaseModel):
    token: str = Field(min_length=43, max_length=43)


class Reset(Token, PasswordBody):
    pass


class Named(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    parent: str | None = Field(default=None, max_length=32)


class Upload(Named):
    size: int = Field(ge=0, le=2**53 - 1)
    sha256: str = Field(pattern="^[a-f0-9]{64}$")


class Share(BaseModel):
    hours: int = Field(default=24, ge=1, le=720)


def create_app(settings, mailer):
    root = checked_directory(settings.directory)
    db = Database(root / ".server" / "storage.sqlite3")
    files = Files(db, settings)
    accounts = Accounts(db, settings, mailer)

    async def network_presence():
        from .network_client import NetworkClient

        client = NetworkClient(settings.directory)
        if not client.binding_path.exists():
            return
        while True:
            try:
                if not app.state.update_gate.snapshot()["paused"]:
                    tunnel = getattr(app.state, "public_tunnel", None)
                    online = bool(
                        tunnel
                        and tunnel.snapshot().get("status") == "connected"
                        and client.binding()["url"] == settings.origin
                    )
                    await asyncio.to_thread(client.heartbeat, settings.access_mode, online)
            except (OSError, ValueError, RuntimeError):
                pass
            await asyncio.sleep(30)

    async def maintenance():
        while True:
            await asyncio.sleep(30)
            if app.state.update_gate.snapshot()["paused"]:
                continue
            try:
                await asyncio.to_thread(files.maintain)
            except (OSError, sqlite3.Error):
                # Retry on the next pass; queued paths remain durable.
                pass

    @asynccontextmanager
    async def lifespan(app):
        with files.pool.leases():
            if not getattr(app.state, "update_probe", False):
                await asyncio.to_thread(files.recover)
            factory = getattr(app.state, "control_factory", None)
            mesh = getattr(app.state, "mesh_node", None)
            control, cleaner, presence = None, None, None
            try:
                if mesh:
                    await mesh.start()
                control = factory() if factory else None
                cleaner = asyncio.create_task(maintenance())
                if not getattr(app.state, "update_probe", False):
                    presence = asyncio.create_task(network_presence())
                yield
            finally:
                if presence:
                    presence.cancel()
                    with suppress(asyncio.CancelledError):
                        await presence
                if cleaner:
                    cleaner.cancel()
                    with suppress(asyncio.CancelledError):
                        await cleaner
                tunnel = getattr(app.state, "public_tunnel", None)
                if tunnel and not getattr(tunnel, "temporary", True):
                    # Keep owner control in "stopping" until the public share is removed.
                    await asyncio.to_thread(tunnel.close)
                if mesh:
                    await mesh.close()
                if control:
                    await asyncio.to_thread(control.close)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.db, app.state.files, app.state.accounts = db, files, accounts
    web = Path(__file__).parent / "web"

    app.add_middleware(SecurityMiddleware, settings=settings)
    from .update_gate import UpdateGate, UpdateGateMiddleware

    app.state.update_gate = UpdateGate()
    app.add_middleware(UpdateGateMiddleware, gate=app.state.update_gate)

    @app.exception_handler(ClientDisconnect)
    async def disconnected(request, exc):
        return JSONResponse(
            {"detail": "Соединение прервано. Загрузку можно продолжить"}, status_code=499
        )

    @app.exception_handler(VolumeError)
    async def volume_unavailable(request, exc):
        return JSONResponse(
            {"detail": "Диск хранения недоступен. Подключите выбранный диск и повторите попытку"},
            status_code=503,
        )

    @app.exception_handler(RequestValidationError)
    async def validation(request, exc):
        return JSONResponse(
            {
                "detail": "Проверьте поля. Пароль: от 12 до 128 символов; email должен быть корректным"
            },
            status_code=422,
        )

    @app.exception_handler(OSError)
    async def storage_error(request, exc):
        if exc.errno == errno.ENOSPC:
            return JSONResponse(
                {"detail": "Диск сервера заполнен. Освободите место и продолжите загрузку"},
                status_code=507,
            )
        return JSONResponse(
            {"detail": "Файл временно недоступен. Повторите попытку"}, status_code=503
        )

    @app.exception_handler(sqlite3.OperationalError)
    async def database_error(request, exc):
        return JSONResponse(
            {"detail": "Не удалось сохранить изменение. Повторите попытку"}, status_code=503
        )

    @app.get("/api/network/info")
    def network_info():
        from .network_client import NetworkClient
        client = NetworkClient(settings.directory)
        if not client.binding_path.exists():
            return {"managed": False}
        return {"managed": True, "sign_in_url": client.service()["origin"] + "/?server=" + client.binding()["installation"]}

    @app.post("/api/network/join")
    async def network_join(request: Request):
        from .network_client import accept_login

        accounts.rate("central-login/" + accounts.source(request), 30, 600)
        return await asyncio.to_thread(accept_login, settings, accounts, await request.json())

    @app.post("/api/register")
    async def register(body: Email, request: Request):
        return await accounts.register(body.email, opaque(), request)

    @app.post("/api/login")
    async def login(body: Credentials, request: Request):
        return await accounts.login(
            body.email, body.password.get_secret_value(), body.remember, request
        )

    @app.post("/api/verify")
    async def verify(body: Reset, request: Request):
        accounts.rate("confirm/ip/" + accounts.source(request), 20, 600)
        return await accounts.verify(body.token, body.password.get_secret_value())

    @app.post("/api/resend")
    async def resend(body: Email, request: Request):
        return await accounts.resend(body.email, "verify", request)

    @app.post("/api/forgot")
    async def forgot(body: Email, request: Request):
        return await accounts.resend(body.email, "reset", request)

    @app.post("/api/reset")
    async def reset(body: Reset, request: Request):
        accounts.rate("password/ip/" + accounts.source(request), 20, 600)
        return await accounts.reset(body.token, body.password.get_secret_value())

    @app.post("/api/logout")
    def logout(request: Request):
        return accounts.logout(request)

    @app.get("/api/me")
    def me(request: Request):
        user = accounts.current(request)
        with db.connect() as connection:
            used = connection.execute(
                "SELECT coalesce(sum(size),0) FROM entries WHERE owner=?", (user["id"],)
            ).fetchone()[0]
        return {
            "user": {"email": user["email"]},
            "csrf": user["csrf"],
            "used": used,
            "quota": settings.quota_bytes,
            "upload_chunk_bytes": min(
                settings.max_chunk_bytes,
                getattr(app.state.public_tunnel, "upload_chunk_bytes", 8192),
            )
            if hasattr(app.state, "public_tunnel")
            else settings.max_chunk_bytes,
        }

    @app.get("/api/files")
    def listing(request: Request, parent: str | None = None):
        return files.listing(accounts.current(request)["id"], parent)

    @app.post("/api/folders")
    def folder(body: Named, request: Request):
        return files.folder(accounts.current(request)["id"], body.name, body.parent)

    @app.patch("/api/files/{ident}")
    def rename(ident: str, body: Named, request: Request):
        return files.rename(accounts.current(request)["id"], ident, body.name)

    @app.delete("/api/files/{ident}")
    def delete(ident: str, request: Request):
        return files.delete(accounts.current(request)["id"], ident)

    def content(item, download):
        path = files.blob(item["owner"], item["id"])
        if not path.is_file():
            raise HTTPException(404, "Файл отсутствует на диске сервера")
        # Text is rendered as text; HTML and SVG can never execute in our origin.
        with path.open("rb") as f:
            head = f.read(4096)
        mime = "application/octet-stream"
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif head.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif head.startswith((b"GIF87a", b"GIF89a")):
            mime = "image/gif"
        elif head.startswith(b"RIFF") and head[8:12] == b"WEBP":
            mime = "image/webp"
        elif head[4:8] == b"ftyp":
            mime = "video/mp4"
        else:
            try:
                head.decode("utf-8")
                if b"\x00" not in head:
                    mime = "text/plain; charset=utf-8"
            except UnicodeDecodeError:
                pass
        response = FileResponse(
            path,
            filename=item["name"],
            media_type=mime,
            content_disposition_type="attachment" if download else "inline",
        )
        response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        return response

    @app.get("/api/files/{ident}/content")
    def download(ident: str, request: Request, attachment: bool = False):
        item = files.entry(accounts.current(request)["id"], ident)
        if item["kind"] != "file":
            raise HTTPException(400, "Выберите файл")
        return content(item, attachment)

    @app.get("/api/uploads")
    def uploads(request: Request):
        owner = accounts.current(request)["id"]
        with db.connect() as connection:
            return [
                dict(r)
                for r in connection.execute(
                    "SELECT * FROM uploads WHERE owner=? AND state='uploading' ORDER BY created",
                    (owner,),
                )
            ]

    @app.post("/api/uploads")
    def upload(body: Upload, request: Request):
        return files.upload(
            accounts.current(request)["id"], body.name, body.parent, body.size, body.sha256
        )

    @app.get("/api/uploads/{ident}")
    def status(ident: str, request: Request):
        return files.status(accounts.current(request)["id"], ident)

    @app.put("/api/uploads/{ident}")
    async def append(ident: str, request: Request):
        try:
            offset = int(request.headers.get("upload-offset", "-1"))
        except ValueError:
            raise HTTPException(400, "Некорректное смещение") from None
        return await files.append(accounts.current(request)["id"], ident, offset, request)

    @app.post("/api/uploads/{ident}/complete")
    async def complete(ident: str, request: Request):
        return await files.complete(accounts.current(request)["id"], ident)

    @app.delete("/api/uploads/{ident}")
    async def cancel(ident: str, request: Request):
        return await files.cancel(accounts.current(request)["id"], ident)

    @app.post("/api/files/{ident}/shares")
    def share(ident: str, body: Share, request: Request):
        return files.share(accounts.current(request)["id"], ident, body.hours)

    @app.get("/api/shares")
    def shares(request: Request):
        owner = accounts.current(request)["id"]
        with db.connect() as connection:
            rows = connection.execute(
                "SELECT s.id,s.expires,s.revoked,e.name FROM shares s JOIN entries e ON e.id=s.entry WHERE s.owner=? ORDER BY s.created DESC",
                (owner,),
            ).fetchall()
        return [
            {**dict(row), "url": settings.origin + "/s/" + files.token(row["id"])} for row in rows
        ]

    @app.delete("/api/shares/{ident}")
    def revoke(ident: str, request: Request):
        owner = accounts.current(request)["id"]
        with db.transaction() as connection:
            if not connection.execute(
                "UPDATE shares SET revoked=1 WHERE id=? AND owner=?", (ident, owner)
            ).rowcount:
                raise HTTPException(404, "Ссылка не найдена")
        return {"message": "Ссылка отключена"}

    @app.get("/api/public/{token}")
    def public(token: str):
        item = files.shared(token)
        return {key: item[key] for key in ("name", "size", "expires")}

    @app.get("/api/public/{token}/content")
    def public_content(token: str, attachment: bool = False):
        return content(files.shared(token), attachment)

    @app.get("/health")
    def health():
        return {"status": "ok", "version": __version__}

    app.mount("/assets", StaticFiles(directory=web), name="assets")

    @app.get("/")
    @app.get("/verify")
    @app.get("/reset")
    @app.get("/s/{token}")
    def page():
        return FileResponse(web / "index.html")

    return app
