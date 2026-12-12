"""One operator zrok account, durable per-install API credentials, deny-by-default API.

The upstream controller is private: publishing it beside this gateway defeats isolation.
Only this process receives the operator token. File bytes do not pass through this app.
"""

import argparse
import asyncio
import base64
import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from .accounts import Accounts
from .app import Credentials, Email, Reset
from .database import Database, opaque
from .http import SecurityMiddleware
from .settings import Settings


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def key_id(public):
    raw = base64.b64decode(public, validate=True)
    if len(raw) != 32:
        raise ValueError("Invalid key")
    return hashlib.sha256(raw).hexdigest()


def endpoint(value, private=False):
    parsed = urlsplit(value)
    if (
        (
            parsed.scheme != "https"
            and not (
                private
                and parsed.scheme == "http"
                and parsed.hostname in {"127.0.0.1", "localhost"}
            )
        )
        or not parsed.hostname
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Expected HTTPS origin (private upstream may use loopback HTTP)")
    return value.rstrip("/")


def secret_file(path, size):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(os.urandom(size))
    except FileExistsError:
        pass
    result = path.read_bytes()
    if len(result) != size:
        raise ValueError("Invalid private service key")
    return result


class Upstream:
    def __init__(self, origin, token, transport=None):
        self.origin, self.token = endpoint(origin, private=True), token
        self.transport = transport

    async def call(self, method, path, body=None):
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=60, follow_redirects=False, trust_env=False
            ) as client:
                async with client.stream(
                    method,
                    self.origin + "/api/v2" + path,
                    json=body,
                    headers={
                        "X-TOKEN": self.token,
                        "Accept": "application/zrok.v1+json",
                        "Content-Type": "application/zrok.v1+json",
                    },
                ) as response:
                    data = bytearray()
                    async for block in response.aiter_bytes():
                        data.extend(block)
                        if len(data) > 2 * 1024**2:
                            raise ValueError()
                    value = json.loads(data) if data else None
                    return response.status_code, value
        except (httpx.HTTPError, ValueError):
            raise HTTPException(503, "Шлюз подключения временно недоступен") from None


class Registry:
    def __init__(self, folder, upstream, origin, domain, namespace="public", private_lab=False):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.origin = endpoint(origin, private=private_lab)
        # Validate the suffix without accepting arbitrary URL paths or ports.
        if (
            urlsplit("https://" + domain).hostname != domain
            or "." not in domain
            or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-." for c in domain)
        ):
            raise ValueError("Invalid public DNS suffix")
        self.domain, self.namespace, self.upstream = domain, namespace, upstream
        self.signer = Ed25519PrivateKey.from_private_bytes(
            secret_file(self.folder / "signing.key", 32)
        )
        self.box = Fernet(base64.urlsafe_b64encode(secret_file(self.folder / "sealing.key", 32)))
        self.path = self.folder / "network.sqlite3"
        self.lock = asyncio.Lock()
        with self.db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS pairs(id TEXT PRIMARY KEY, public TEXT NOT NULL, code TEXT UNIQUE NOT NULL, expires INTEGER NOT NULL, owner TEXT, port INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS installs(id TEXT PRIMARY KEY, public TEXT NOT NULL, owner TEXT NOT NULL, name TEXT UNIQUE NOT NULL, port INTEGER NOT NULL, credential TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL, environment TEXT, phase TEXT NOT NULL DEFAULT 'new', revoked INTEGER NOT NULL DEFAULT 0, last_seen INTEGER NOT NULL DEFAULT 0, access_mode TEXT NOT NULL DEFAULT 'closed');
            CREATE TABLE IF NOT EXISTS nonces(id TEXT NOT NULL, nonce TEXT NOT NULL, expires INTEGER NOT NULL, PRIMARY KEY(id,nonce));
            CREATE TABLE IF NOT EXISTS limits(key TEXT PRIMARY KEY, period INTEGER NOT NULL, count INTEGER NOT NULL);
            """)
            for table in ("pairs", "installs"):
                if "display_name" not in {
                    r["name"] for r in db.execute("PRAGMA table_info(" + table + ")")
                }:
                    db.execute(
                        "ALTER TABLE "
                        + table
                        + " ADD COLUMN display_name TEXT NOT NULL DEFAULT 'Cloud Storage'"
                    )
            if "reserved" not in {r["name"] for r in db.execute("PRAGMA table_info(installs)")}:
                db.execute("ALTER TABLE installs ADD COLUMN reserved INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def rate(self, key, maximum, seconds):
        now = int(time.time())
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM limits WHERE period<?", (now - 86400,))
            row = db.execute("SELECT * FROM limits WHERE key=?", (key,)).fetchone()
            period = row["period"] if row and row["period"] > now - seconds else now
            count = row["count"] + 1 if row and period == row["period"] else 1
            if count > maximum:
                raise HTTPException(
                    429, "Слишком много запросов", headers={"Retry-After": str(seconds)}
                )
            db.execute("INSERT OR REPLACE INTO limits VALUES(?,?,?)", (key, period, count))

    def signed(self, value):
        payload = base64.b64encode(canonical(value)).decode()
        return {
            "payload": payload,
            "signature": base64.b64encode(self.signer.sign(payload.encode())).decode(),
        }

    @property
    def public_key(self):
        return base64.b64encode(
            self.signer.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
        ).decode()

    def proof(self, body, path):
        try:
            public = body["public_key"]
            ident = key_id(public)
            if abs(time.time() - body["timestamp"]) > 120 or len(body["nonce"]) != 32:
                raise ValueError()
            message = dict(body)
            signature = base64.b64decode(message.pop("signature"), validate=True)
            Ed25519PublicKey.from_public_bytes(base64.b64decode(public)).verify(
                signature, canonical({"path": path, "body": message})
            )
            with self.db() as db:
                db.execute("DELETE FROM nonces WHERE expires<?", (int(time.time()),))
                db.execute(
                    "INSERT INTO nonces VALUES(?,?,?)",
                    (ident, body["nonce"], int(time.time()) + 240),
                )
            return ident
        except Exception:
            raise HTTPException(
                403, "Подпись установки неверна или запрос уже использован"
            ) from None

    def start_pair(self, ident, body):
        port = body.get("port")
        display_name = body.get("name", "Cloud Storage")
        if (
            not isinstance(display_name, str)
            or not display_name.strip()
            or len(display_name) > 80
            or not display_name.isprintable()
        ):
            raise HTTPException(422, "Укажите название сервера до 80 символов")
        if type(port) is not int or not 1 <= port <= 65535:
            raise HTTPException(422, "Неверный порт")
        with self.db() as db:
            existing = db.execute("SELECT * FROM installs WHERE id=?", (ident,)).fetchone()
            if existing:
                if existing["revoked"]:
                    raise HTTPException(
                        403, "Установка отозвана; восстановите доступ через владельца"
                    )
                return {"status": "linked"}
            row = db.execute("SELECT * FROM pairs WHERE id=?", (ident,)).fetchone()
            if not row or row["expires"] < time.time():
                code = secrets.token_hex(5).upper()
                db.execute(
                    "INSERT OR REPLACE INTO pairs(id,public,code,expires,owner,port,display_name) VALUES(?,?,?,?,NULL,?,?)",
                    (
                        ident,
                        body["public_key"],
                        code,
                        int(time.time()) + 600,
                        port,
                        display_name.strip(),
                    ),
                )
            else:
                code = row["code"]
        return {
            "status": "pending",
            "user_code": code,
            "verification_url": self.origin + "/",
            "expires_in": 600,
        }

    def approve(self, owner, code):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM pairs WHERE code=? AND expires>?", (code, time.time())
            ).fetchone()
            if not row or (row["owner"] and row["owner"] != owner):
                raise HTTPException(404, "Код истёк или не найден")
            if row["owner"] == owner:
                return
            if (
                db.execute(
                    "SELECT count(*) FROM installs WHERE owner=? AND revoked=0", (owner,)
                ).fetchone()[0]
                >= 10
            ):
                raise HTTPException(409, "Достигнут лимит установок закрытого теста")
            token = secrets.token_urlsafe(32)
            for _ in range(10):
                name = "cs-" + secrets.token_hex(12)
                if not db.execute("SELECT 1 FROM installs WHERE name=?", (name,)).fetchone():
                    break
            else:
                raise HTTPException(503, "Не удалось назначить свободный адрес")
            db.execute(
                "INSERT INTO installs(id,public,owner,name,port,credential,token_hash,display_name) VALUES(?,?,?,?,?,?,?,?)",
                (
                    row["id"],
                    row["public"],
                    owner,
                    name,
                    row["port"],
                    self.box.encrypt(token.encode()).decode(),
                    hashlib.sha256(token.encode()).hexdigest(),
                    row["display_name"],
                ),
            )
            db.execute("UPDATE pairs SET owner=? WHERE id=?", (owner, row["id"]))

    def install(self, ident):
        with self.db() as db:
            row = db.execute("SELECT * FROM installs WHERE id=? AND revoked=0", (ident,)).fetchone()
        if not row:
            raise HTTPException(403, "Установка не подключена или отозвана")
        return dict(row)

    def update(self, ident, **values):
        assert set(values) <= {
            "phase",
            "environment",
            "last_seen",
            "access_mode",
            "revoked",
            "name",
            "reserved",
        }
        with self.db() as db:
            db.execute(
                "UPDATE installs SET " + ",".join(k + "=?" for k in values) + " WHERE id=?",
                (*values.values(), ident),
            )

    def credential(self, token):
        if not token or len(token) > 256:
            raise HTTPException(401, "Неверный ключ установки")
        with self.db() as db:
            row = db.execute(
                "SELECT id FROM installs WHERE token_hash=? AND revoked=0",
                (hashlib.sha256(token.encode()).hexdigest(),),
            ).fetchone()
        if not row:
            raise HTTPException(401, "Неверный ключ установки")
        return row["id"]

    async def reserve(self, row):
        # A committed upstream name is idempotent. Never pick another on timeout.
        status, names = await self.upstream.call("GET", "/share/names")
        if names is None and status == 200:
            names = []
        if status != 200 or not isinstance(names, list):
            raise HTTPException(503, "Не удалось проверить адрес")
        own = next(
            (
                n
                for n in names
                if n.get("name") == row["name"] and n.get("namespaceToken") == self.namespace
            ),
            None,
        )
        if own and not row["reserved"]:
            self.update(row["id"], name="cs-" + secrets.token_hex(12))
            raise HTTPException(503, "Адрес уже занят; повторите подключение")
        if not own:
            self.update(row["id"], reserved=2)
            status, _ = await self.upstream.call(
                "POST", "/share/name", {"namespaceToken": self.namespace, "name": row["name"]}
            )
            if status == 409:
                self.update(row["id"], name="cs-" + secrets.token_hex(12), reserved=0)
                raise HTTPException(503, "Повторите подключение: выбран другой свободный адрес")
            if status != 201:
                raise HTTPException(503, "Не удалось назначить адрес")
        status, _ = await self.upstream.call(
            "PATCH",
            "/share/name",
            {"namespaceToken": self.namespace, "name": row["name"], "reserved": True},
        )
        if status != 200:
            raise HTTPException(503, "Не удалось закрепить адрес")
        self.update(row["id"], reserved=1)

    async def binding(self, ident):
        async with self.lock:
            row = self.install(ident)
            await self.reserve(row)
            return self.signed(
                {
                    "installation": ident,
                    "api": self.origin,
                    "namespace": self.namespace,
                    "name": row["name"],
                    "url": "https://" + row["name"] + "." + self.domain,
                    "token": self.box.decrypt(row["credential"].encode()).decode(),
                    "issued_at": int(time.time()),
                }
            )

    async def scoped(self, ident, method, path, body):
        async with self.lock:
            row = self.install(ident)
            env = (
                json.loads(self.box.decrypt(row["environment"].encode()))
                if row["environment"]
                else None
            )
            env_id = env["identity"] if env else None
            name = {"namespaceToken": self.namespace, "name": row["name"]}
            if method == "POST" and path == "/enable":
                if env:
                    return 201, env
                if row["phase"] != "new":
                    raise HTTPException(
                        409, "Подключение требует сверки оператором после прерванной регистрации"
                    )
                self.update(ident, phase="enabling")
                status, result = await self.upstream.call(
                    "POST", path, {"description": "cloud-storage-" + ident, "host": "Cloud Storage"}
                )
                if (
                    status != 201
                    or not isinstance(result, dict)
                    or not result.get("identity")
                    or not result.get("cfg")
                ):
                    raise HTTPException(
                        503, "Регистрация устройства не завершена; требуется сверка"
                    )
                self.update(
                    ident, phase="ready", environment=self.box.encrypt(canonical(result)).decode()
                )
                return 201, result
            if method == "GET" and path in {"/share/names", "/shares"}:
                status, result = await self.upstream.call(method, path)
                if status != 200:
                    raise HTTPException(503, "Не удалось проверить туннель")
                if path == "/share/names":
                    return 200, [
                        n
                        for n in (result or [])
                        if n.get("name") == row["name"]
                        and n.get("namespaceToken") == self.namespace
                    ]
                return 200, {
                    "shares": [
                        s
                        for s in (result.get("shares") or [])
                        if s.get("envZId") == env_id and env_id
                    ]
                }
            if path == "/share/name" and method in {"POST", "PATCH"}:
                if body != (name if method == "POST" else name | {"reserved": True}):
                    raise HTTPException(403, "Изменять можно только собственный адрес")
                status, result = await self.upstream.call(method, path, body)
                return status, result
            if method == "POST" and path == "/share":
                if (
                    not env_id
                    or body.get("envZId") != env_id
                    or body.get("nameSelections") != [name]
                    or body.get("shareMode") != "public"
                    or body.get("backendMode") != "proxy"
                    or body.get("target") != f"http://127.0.0.1:{row['port']}"
                ):
                    raise HTTPException(403, "Разрешён только собственный файловый сервер")
                # Construct a fresh request; ignore optional client-side policy overrides.
                safe = {
                    "envZId": env_id,
                    "nameSelections": [name],
                    "shareMode": "public",
                    "backendMode": "proxy",
                    "target": body["target"],
                    "authScheme": "none",
                    "permissionMode": "closed",
                    "accessGrants": [],
                }
                return await self.upstream.call(method, path, safe)
            if method == "DELETE" and path == "/unshare":
                if (
                    not env_id
                    or set(body) != {"envZId", "shareToken"}
                    or body.get("envZId") != env_id
                ):
                    raise HTTPException(403, "Чужое подключение")
                status, shares = await self.upstream.call("GET", "/shares")
                if status != 200:
                    raise HTTPException(503, "Не удалось проверить подключение")
                if not any(
                    s.get("envZId") == env_id and s.get("shareToken") == body["shareToken"]
                    for s in (shares.get("shares") or [])
                ):
                    raise HTTPException(403, "Чужое подключение")
                return await self.upstream.call(method, path, body)
            if (method, path) in {
                ("GET", "/versions"),
                ("GET", "/configuration"),
                ("POST", "/clientVersionCheck"),
            }:
                safe = (
                    {"clientVersion": str(body.get("clientVersion", ""))[:64]}
                    if method == "POST"
                    else None
                )
                return await self.upstream.call(method, path, safe)
            raise HTTPException(403, "Операция недоступна установке")

    async def revoke(self, ident, owner):
        async with self.lock:
            with self.db() as db:
                row = db.execute(
                    "SELECT * FROM installs WHERE id=? AND owner=?", (ident, owner)
                ).fetchone()
            if not row:
                raise HTTPException(404, "Установка не найдена")
            if row["phase"] in {"revoked", "transferred"}:
                return
            self.update(ident, revoked=1, last_seen=0)
            if row["environment"]:
                env = json.loads(self.box.decrypt(row["environment"].encode()))
                status, _ = await self.upstream.call(
                    "POST", "/disable", {"identity": env["identity"]}
                )
                if status not in {200, 404}:
                    raise HTTPException(503, "Ключ отозван. Повторите отзыв для отключения туннеля")
            self.update(ident, phase="revoked")

    async def transfer(self, ident, owner, code):
        # Revoke the old network identity before moving a reserved name. File payloads
        # are not moved and the old credential never becomes valid again.
        with self.db() as db:
            pair = db.execute(
                "SELECT * FROM pairs WHERE code=? AND expires>?", (code, time.time())
            ).fetchone()
            old = db.execute(
                "SELECT * FROM installs WHERE id=? AND owner=?", (ident, owner)
            ).fetchone()
        if not pair or not old or pair["id"] == ident or (pair["owner"] and pair["owner"] != owner):
            raise HTTPException(404, "Установка или код не найдены")
        if old["phase"] == "transferred":
            raise HTTPException(409, "Адрес уже перенесён")
        with self.db() as db:
            new = db.execute("SELECT * FROM installs WHERE id=?", (pair["id"],)).fetchone()
        if new and (new["phase"] != "new" or new["reserved"]):
            raise HTTPException(409, "Для переноса нужна новая установка без выданного адреса")
        await self.revoke(ident, owner)
        async with self.lock:
            self.approve(owner, code)
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute(
                    "SELECT * FROM installs WHERE id=? AND owner=?", (ident, owner)
                ).fetchone()
                if current["phase"] == "transferred":
                    raise HTTPException(409, "Адрес уже перенесён")
                new = db.execute("SELECT * FROM installs WHERE id=?", (pair["id"],)).fetchone()
                if new["phase"] != "new" or new["reserved"]:
                    raise HTTPException(
                        409, "Для переноса нужна новая установка без выданного адреса"
                    )
                db.execute(
                    "UPDATE installs SET name=?,phase='transferred',reserved=0 WHERE id=?",
                    ("retired-" + secrets.token_hex(12), ident),
                )
                db.execute(
                    "UPDATE installs SET name=?,reserved=? WHERE id=?",
                    (current["name"], current["reserved"], pair["id"]),
                )


def create_hub(settings, mailer, registry):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SecurityMiddleware, settings=settings)
    accounts = Accounts(Database(settings.directory / "accounts.sqlite3"), settings, mailer)
    app.state.registry, app.state.accounts = registry, accounts
    web = Path(__file__).parent / "web"

    async def object_body(request):
        try:
            value = await request.json()
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except ValueError:
            raise HTTPException(400, "Неверный запрос") from None

    @app.get("/")
    @app.get("/verify")
    @app.get("/reset")
    def page():
        return FileResponse(web / "hub.html")

    @app.get("/hub.js")
    def script():
        return FileResponse(web / "hub.js")

    @app.get("/style.css")
    def style():
        return FileResponse(web / "style.css")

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
        accounts.rate("confirm/" + accounts.source(request), 20, 600)
        return await accounts.verify(body.token, body.password.get_secret_value())

    @app.post("/api/reset")
    async def reset(body: Reset, request: Request):
        accounts.rate("reset/" + accounts.source(request), 20, 600)
        return await accounts.reset(body.token, body.password.get_secret_value())

    @app.post("/api/resend")
    async def resend(body: Email, request: Request):
        return await accounts.resend(body.email, "verify", request)

    @app.post("/api/forgot")
    async def forgot(body: Email, request: Request):
        return await accounts.resend(body.email, "reset", request)

    @app.post("/api/logout")
    def logout(request: Request):
        return accounts.logout(request)

    @app.get("/api/me")
    def me(request: Request):
        user = accounts.current(request)
        return {"user": {"email": user["email"]}, "csrf": user["csrf"]}

    @app.post("/api/network/pair")
    async def pair(request: Request):
        registry.rate("pair/" + accounts.source(request), 30, 600)
        body = await object_body(request)
        ident = registry.proof(body, "/api/network/pair")
        return registry.start_pair(ident, body)

    @app.post("/api/network/approve")
    async def approve(request: Request):
        user = accounts.current(request)
        registry.rate("approve/" + user["id"], 30, 600)
        body = await object_body(request)
        code = str(body.get("code", "")).strip().upper()
        registry.approve(user["id"], code)
        return {"ok": True}

    @app.post("/api/network/binding")
    async def binding(request: Request):
        body = await object_body(request)
        ident = registry.proof(body, "/api/network/binding")
        registry.rate("binding/" + ident, 60, 600)
        with registry.db() as db:
            row = db.execute("SELECT id FROM installs WHERE id=?", (ident,)).fetchone()
        if not row:
            return {"status": "pending"}
        return await registry.binding(ident)

    @app.post("/api/network/heartbeat")
    async def heartbeat(request: Request):
        body = await object_body(request)
        ident = registry.proof(body, "/api/network/heartbeat")
        registry.install(ident)
        mode = body.get("access_mode")
        if mode not in {"open", "closed"}:
            raise HTTPException(422, "Неверный режим")
        registry.update(
            ident, last_seen=int(time.time()) if body.get("online") is True else 0, access_mode=mode
        )
        return {"ok": True}

    @app.get("/api/network/servers")
    def servers(request: Request):
        user = accounts.current(request)
        with registry.db() as db:
            rows = db.execute(
                "SELECT id,name,owner,last_seen,access_mode,revoked,display_name FROM installs WHERE (revoked=0 OR owner=?) AND phase!='transferred'",
                (user["id"],),
            ).fetchall()
        return {
            "servers": [
                {
                    "id": r["id"],
                    "name": r["display_name"],
                    "url": "https://" + r["name"] + "." + registry.domain,
                    "online": not r["revoked"] and r["last_seen"] > time.time() - 90,
                    "revoked": bool(r["revoked"]),
                    "access_mode": r["access_mode"],
                    "owned": r["owner"] == user["id"],
                }
                for r in rows
            ]
        }

    @app.post("/api/network/revoke")
    async def revoke(request: Request):
        user = accounts.current(request)
        body = await object_body(request)
        await registry.revoke(str(body.get("installation", "")), user["id"])
        return {"ok": True}

    @app.post("/api/network/transfer")
    async def transfer(request: Request):
        user = accounts.current(request)
        body = await object_body(request)
        await registry.transfer(
            str(body.get("installation", "")), user["id"], str(body.get("code", "")).strip().upper()
        )
        return {"ok": True}

    @app.post("/api/network/join")
    async def join(request: Request):
        user = accounts.current(request)
        ident = str((await object_body(request)).get("installation", ""))
        row = registry.install(ident)
        if row["last_seen"] <= time.time() - 90:
            raise HTTPException(409, "Сервер не в сети")
        ticket = registry.signed(
            {
                "owner": row["owner"] == user["id"],
                "purpose": "server-login",
                "audience": ident,
                "user": user["id"],
                "email": user["email"],
                "expires": int(time.time()) + 60,
                "nonce": secrets.token_hex(16),
            }
        )
        return {
            "url": "https://"
            + row["name"]
            + "."
            + registry.domain
            + "/#cloud-login="
            + base64.urlsafe_b64encode(canonical(ticket)).decode()
        }

    @app.api_route("/api/v2/{path:path}", methods=["GET", "POST", "PATCH", "DELETE", "PUT"])
    async def scoped(path: str, request: Request):
        public_operation = (request.method, "/" + path) in {
            ("GET", "/versions"),
            ("GET", "/configuration"),
            ("POST", "/clientVersionCheck"),
        }
        ident = (
            None if public_operation else registry.credential(request.headers.get("X-TOKEN", ""))
        )
        registry.rate("api/" + (ident or accounts.source(request)), 300, 60)
        if request.url.query:
            raise HTTPException(403, "Параметры запроса запрещены")
        raw = await request.body()
        try:
            body = json.loads(raw) if raw else {}
            if not isinstance(body, dict):
                raise ValueError()
        except ValueError:
            raise HTTPException(400, "Неверный запрос") from None
        if public_operation:
            safe = (
                {"clientVersion": str(body.get("clientVersion", ""))[:64]}
                if request.method == "POST"
                else None
            )
            status, result = await registry.upstream.call(request.method, "/" + path, safe)
        else:
            status, result = await registry.scoped(ident, request.method, "/" + path, body)
        if status not in {200, 201, 404, 409}:
            raise HTTPException(503, "Не удалось выполнить операцию подключения")
        return JSONResponse(result, status_code=status, media_type="application/zrok.v1+json")

    return app


def main():
    import uvicorn

    from .mail import configured_mailer

    parser = argparse.ArgumentParser(description="Operator-only Cloud Storage network service")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--export-descriptor", type=Path)
    args = parser.parse_args()
    value = json.loads(args.config.read_text())
    root = Path(value["directory"]).resolve()
    settings = Settings(root, public_url=value["origin"])
    # Secret is read from the operator environment, never command arguments or public JSON.
    token = os.environ.get("CLOUD_STORAGE_ZROK_ACCOUNT_TOKEN")
    if not token:
        raise ValueError("Set CLOUD_STORAGE_ZROK_ACCOUNT_TOKEN in the private operator environment")
    registry = Registry(
        root / "network", Upstream(value["upstream"], token), value["origin"], value["domain"]
    )
    if args.export_descriptor:
        from .control import atomic_json

        atomic_json(
            args.export_descriptor,
            {"format": 1, "origin": registry.origin, "public_key": registry.public_key},
        )
        print(
            "Публичное описание сервиса сохранено. Секреты не включены; внешняя доступность не проверена."
        )
        return
    app = create_hub(settings, configured_mailer(), registry)
    uvicorn.run(app, host="127.0.0.1", port=value.get("port", 8810), access_log=False)


if __name__ == "__main__":
    main()
