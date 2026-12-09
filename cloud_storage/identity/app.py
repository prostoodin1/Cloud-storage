"""Private-pilot identity authority. Disabled unless explicitly configured and published.

Passwords never cross the authority/storage boundary. All opaque credentials are
stored as hashes; state changes and one-use redemption use SQLite transactions.
"""

from __future__ import annotations

import base64
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from argon2.exceptions import VerificationError
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, SecretStr

from .crypto import SigningKey, b64, totp, verify_statement
from .store import Store, digest, now, token

COOKIE = "cs_identity"
ASSETS = Path(__file__).with_name("web")


@dataclass
class IdentityConfig:
    directory: Path
    origin: str
    emails: frozenset[str]
    mailer: object  # callable(email, purpose, link); no development token echo endpoint
    captcha: object  # callable(token, remote_ip, action) -> bool; fail closed
    captcha_sitekey: str = ""
    server_origins: frozenset[str] = frozenset()
    enrollment_key: object = None


class Registration(BaseModel):
    email: str = Field(max_length=254)
    password: SecretStr = Field(min_length=12, max_length=128)
    name: str = Field(min_length=1, max_length=80)
    captcha_token: str = Field(default="", max_length=2048)
    context: str = Field(default="", max_length=2048)


class Login(BaseModel):
    email: str = Field(max_length=254)
    password: SecretStr = Field(max_length=128)
    otp: str = Field(default="", max_length=80)
    device: str = Field(default="Браузер", min_length=1, max_length=100)
    captcha_token: str = Field(default="", max_length=2048)


class EmailAction(BaseModel):
    email: str = Field(max_length=254)
    captcha_token: str = Field(default="", max_length=2048)


class Action(BaseModel):
    token: str = Field(min_length=1, max_length=256)


class Reset(Action):
    password: SecretStr = Field(min_length=12, max_length=128)


class ConfirmMfa(BaseModel):
    code: str = Field(min_length=6, max_length=6)


class Reauthenticate(BaseModel):
    password: SecretStr = Field(max_length=128)
    otp: str = Field(default="", max_length=80)


class EmailChange(BaseModel):
    email: str = Field(max_length=254)
    password: SecretStr = Field(max_length=128)
    otp: str = Field(default="", max_length=80)


class OAuthApproval(BaseModel):
    client_id: str
    redirect_uri: str = Field(max_length=512)
    code_challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    state: str = Field(min_length=16, max_length=256)


class OAuthToken(BaseModel):
    grant_type: str
    client_id: str = Field(default="", max_length=50)
    code: str = Field(default="", max_length=256)
    redirect_uri: str = Field(default="", max_length=512)
    code_verifier: str = Field(default="", max_length=128)
    refresh_token: str = Field(default="", max_length=256)


class ServerInput(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    origin: str = Field(max_length=512)
    quota_gib: int = Field(ge=1, le=10240)
    proof: str = Field(min_length=10, max_length=8192)


class InviteInput(BaseModel):
    email: str = Field(max_length=254)
    quota_gib: int = Field(ge=1, le=10240)
    permission: str = Field(pattern="^(read|write)$")


class Heartbeat(BaseModel):
    ready: bool


class LegacyMigration(BaseModel):
    account: str = Field(min_length=10, max_length=100)
    local_user: str = Field(min_length=1, max_length=100)
    quota_bytes: int = Field(ge=1024**3, le=2**63 - 1)


def canonical_email(value):
    value = value.strip().casefold()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
        raise HTTPException(422, "Введите корректный email")
    return value


def valid_redirect(client, value):
    parsed = urlsplit(value)
    if client == "windows":
        return (
            parsed.scheme == "http"
            and parsed.hostname == "127.0.0.1"
            and parsed.port is not None
            and parsed.path == "/callback"
            and not parsed.username
            and not parsed.query
            and not parsed.fragment
        )
    return client == "android" and value == "cloudstorage://oauth/callback"


def create_app(config: IdentityConfig):
    app = FastAPI(title="Cloud Storage identity", docs_url=None, redoc_url=None)
    store = Store(config.directory / "identity.sqlite3")
    signing = SigningKey(config.directory / "signing.pem")
    app.state.store, app.state.config = store, config
    app.state.signing = signing

    @app.middleware("http")
    async def security(request: Request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            length = request.headers.get("content-length")
            if length and (not length.isdecimal() or int(length) > 16384):
                return JSONResponse({"detail": "Слишком большой запрос"}, 413)
            # Bound actual bytes, including chunked requests, before JSON parsing.
            raw = bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 16384:
                    return JSONResponse({"detail": "Слишком большой запрос"}, 413)
            request._body = bytes(raw)
            if request.headers.get("origin") and request.headers["origin"] != config.origin:
                return JSONResponse({"detail": "Запрос с другого сайта запрещён"}, 403)
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'self'; script-src 'self' https://challenges.cloudflare.com; style-src 'self'; img-src 'self' data:; frame-src https://challenges.cloudflare.com; connect-src 'self' https://challenges.cloudflare.com; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
            }
        )
        return response

    def limited(request, email="", purpose="auth"):
        ip = request.client.host if request.client else "unknown"
        if not store.limit(f"{purpose}:ip:{ip}", 30) or (
            email and not store.limit(f"{purpose}:email:{digest(email)}", 10)
        ):
            raise HTTPException(
                429, "Слишком много попыток. Подождите 5 минут", headers={"Retry-After": "300"}
            )

    def challenge(request, value, action):
        limited(request, purpose=action)
        ip = request.client.host if request.client else ""
        if not value or not config.captcha(value, ip, action):
            raise HTTPException(403, "Пройдите проверку от спама")

    def authenticate(request, mutation=True):
        auth = request.headers.get("authorization", "")
        native = auth.startswith("Bearer ")
        value = auth[7:] if native else request.cookies.get(COOKIE, "")
        if not value or len(value) > 256:
            raise HTTPException(401, "Войдите в Cloud Storage")
        with store.db() as db:
            if db.execute("SELECT count(*) FROM servers WHERE enabled=1").fetchone()[0] >= 10:
                raise HTTPException(409, "Достигнут лимит серверов закрытого теста")
            row = db.execute(
                "SELECT s.*,a.email,a.name,a.verified,a.totp FROM sessions s JOIN accounts a ON a.id=s.account WHERE s.hash=? AND s.expires>? AND s.absolute_expires>? AND s.version=a.version AND s.kind=?",
                (digest(value), now(), now(), "access" if native else "browser"),
            ).fetchone()
        if row is None:
            raise HTTPException(401, "Сеанс завершён. Войдите снова")
        if not native and mutation and request.method not in {"GET", "HEAD"}:
            if request.headers.get("origin") != config.origin or not secrets.compare_digest(
                request.headers.get("x-csrf-token", ""), row["csrf"]
            ):
                raise HTTPException(403, "Обновите страницу и повторите действие")
        return row

    def require_owner(request, server):
        account = authenticate(request)
        with store.db() as db:
            row = db.execute("SELECT * FROM servers WHERE id=? AND enabled=1", (server,)).fetchone()
        if row is None or row["owner"] != account["account"]:
            raise HTTPException(403, "Требуются права владельца")
        if not account["totp"]:
            raise HTTPException(403, "Для управления сервером включите двухфакторную защиту")
        return account, row

    def action_row(db, value, purpose):
        row = db.execute(
            "SELECT * FROM actions WHERE hash=? AND purpose=? AND expires>?",
            (digest(value), purpose, now()),
        ).fetchone()
        if row is None:
            raise HTTPException(400, "Ссылка недействительна или истекла")
        return row

    def send(email, purpose, value):
        if not store.limit("email-total", 100, 86400) or not store.limit(
            "email-target:" + digest(email), 10, 86400
        ):
            raise HTTPException(
                429,
                "Достигнут лимит писем закрытого теста. Повторите позже",
                headers={"Retry-After": "3600"},
            )
        try:
            config.mailer(
                email,
                purpose,
                config.origin + "/account/#" + urlencode({"action": purpose, "token": value}),
            )
        except Exception:
            raise HTTPException(
                503, "Письмо не отправлено. Повторите позже; аккаунт не потерян"
            ) from None

    def verify_otp(db, account, code):
        if not account["totp"]:
            return True
        for step in (now() // 30 - 1, now() // 30, now() // 30 + 1):
            if step > account["last_totp"] and secrets.compare_digest(
                totp(account["totp"], step), code
            ):
                db.execute("UPDATE accounts SET last_totp=? WHERE id=?", (step, account["id"]))
                return True
        removed = db.execute(
            "DELETE FROM recovery WHERE account=? AND hash=?", (account["id"], digest(code))
        )
        return removed.rowcount == 1

    @app.get("/v2/config")
    def settings():
        return {
            "enabled": True,
            "mode": "private-pilot",
            "captcha_sitekey": config.captcha_sitekey,
            "issuer": config.origin,
            "public_key": signing.public,
        }

    @app.get("/v2/health")
    def health():
        return {"status": "ok", "service": "identity"}

    @app.post("/v2/accounts", status_code=202)
    def register(body: Registration, request: Request):
        email = canonical_email(body.email)
        challenge(request, body.captcha_token, "register")
        limited(request, email, "register-email")
        # A private pilot explicitly rejects unsupported recipients before any mail.
        if email not in config.emails:
            raise HTTPException(403, "Закрытый тест: попросите организатора добавить ваш email")
        encoded = store.hasher.hash(body.password.get_secret_value())
        with store.db() as db:
            row = db.execute("SELECT * FROM accounts WHERE email=?", (email,)).fetchone()
            if row is None:
                uid = token()
                db.execute(
                    "INSERT INTO accounts(id,email,name,password) VALUES(?,?,?,?)",
                    (uid, email, body.name.strip(), encoded),
                )
                value = store.action(db, uid, "verify", body.context, ttl=86400)
            else:
                if not row["verified"]:
                    db.execute(
                        "UPDATE accounts SET password=?,name=? WHERE id=?",
                        (encoded, body.name.strip(), row["id"]),
                    )
                value = (
                    store.action(db, row["id"], "verify", body.context, ttl=86400)
                    if not row["verified"]
                    else None
                )
        if value:
            send(email, "verify", value)
        return {
            "message": "Если адрес можно зарегистрировать, письмо подтверждения отправлено. Проверьте почту."
        }

    @app.post("/v2/accounts/verify")
    def verify_email(body: Action, request: Request):
        limited(request)
        with store.db() as db:
            action = action_row(db, body.token, "verify")
            db.execute("UPDATE accounts SET verified=1 WHERE id=?", (action["account"],))
            db.execute("DELETE FROM actions WHERE hash=?", (action["hash"],))
            value = store.session(db, action["account"], "Браузер")
        response = JSONResponse(
            {"message": "Email подтверждён", "next": "servers", "context": action["payload"]}
        )
        response.set_cookie(
            COOKIE,
            value,
            max_age=30 * 86400,
            secure=config.origin.startswith("https:"),
            httponly=True,
            samesite="lax",
            path="/",
        )
        return response

    @app.post("/v2/accounts/bootstrap")
    def finish_bootstrap(body: Reset, request: Request):
        limited(request)
        encoded = store.hasher.hash(body.password.get_secret_value())
        with store.db() as db:
            action = action_row(db, body.token, "bootstrap")
            account = db.execute(
                "SELECT * FROM accounts WHERE id=?", (action["account"],)
            ).fetchone()
            if account["verified"]:
                raise HTTPException(409, "Аккаунт уже настроен. Используйте обычный вход")
            db.execute(
                "UPDATE accounts SET password=?,verified=1,version=version+1 WHERE id=?",
                (encoded, action["account"]),
            )
            db.execute("DELETE FROM sessions WHERE account=?", (action["account"],))
            db.execute("DELETE FROM actions WHERE account=?", (action["account"],))
            db.execute("DELETE FROM codes WHERE account=?", (action["account"],))
            value = store.session(db, action["account"], "Браузер")
            store.audit(db, action["account"], "account.bootstrapped")
        response = JSONResponse({"message": "Аккаунт готов. Подключите свой сервер."})
        response.set_cookie(
            COOKIE,
            value,
            max_age=30 * 86400,
            secure=config.origin.startswith("https:"),
            httponly=True,
            samesite="lax",
            path="/",
        )
        return response

    @app.post("/v2/sessions")
    def login(body: Login, request: Request):
        email = canonical_email(body.email)
        challenge(request, body.captcha_token, "login")
        limited(request, email, "login-email")
        with store.db() as db:
            account = db.execute("SELECT * FROM accounts WHERE email=?", (email,)).fetchone()
        try:
            store.hasher.verify(
                account["password"] if account else store.dummy_hash,
                body.password.get_secret_value(),
            )
        except VerificationError:
            raise HTTPException(401, "Неверные данные входа") from None
        if not account or not account["verified"]:
            raise HTTPException(401, "Неверные данные входа или email не подтверждён")
        with store.db() as db:
            account = db.execute("SELECT * FROM accounts WHERE id=?", (account["id"],)).fetchone()
            if not verify_otp(db, account, body.otp):
                raise HTTPException(401, "Введите действующий код двухфакторной защиты")
            value = store.session(db, account["id"], body.device)
            store.audit(db, account["id"], "session.created")
        response = JSONResponse({"message": "Вы вошли"})
        response.set_cookie(
            COOKIE,
            value,
            max_age=30 * 86400,
            secure=config.origin.startswith("https:"),
            httponly=True,
            samesite="lax",
            path="/",
        )
        return response

    @app.get("/v2/me")
    def me(request: Request):
        row = authenticate(request)
        return {
            "id": row["account"],
            "email": row["email"],
            "name": row["name"],
            "mfa": bool(row["totp"]),
            "csrf": row["csrf"],
        }

    @app.delete("/v2/sessions/current")
    def logout(request: Request):
        row = authenticate(request)
        with store.db() as db:
            db.execute(
                "DELETE FROM sessions WHERE account=? AND device IN (?,?)",
                (row["account"], row["device"], "android-files-" + row["device"]),
            )
        response = JSONResponse({"message": "Вы вышли"})
        response.delete_cookie(COOKIE, path="/")
        return response

    @app.get("/v2/sessions")
    def sessions(request: Request):
        account = authenticate(request)
        with store.db() as db:
            rows = db.execute(
                "SELECT hash,device,expires,kind FROM sessions s WHERE account=? AND expires>? AND (kind!='refresh' OR NOT EXISTS(SELECT 1 FROM sessions a WHERE a.account=s.account AND a.device=s.device AND a.kind='access' AND a.expires>?))",
                (account["account"], now(), now()),
            ).fetchall()
        return {
            "sessions": [
                {
                    "id": row["hash"],
                    "device": row["device"],
                    "expires": row["expires"],
                    "kind": row["kind"],
                    "current": row["hash"] == account["hash"],
                }
                for row in rows
            ]
        }

    @app.delete("/v2/sessions/{session_id}")
    def revoke_session(session_id: str, request: Request):
        account = authenticate(request)
        with store.db() as db:
            # Refresh and access credentials for a device share a device identifier.
            row = db.execute(
                "SELECT device FROM sessions WHERE hash=? AND account=?",
                (session_id, account["account"]),
            ).fetchone()
            if row:
                db.execute(
                    "DELETE FROM sessions WHERE device IN (?,?) AND account=?",
                    (row["device"], "android-files-" + row["device"], account["account"]),
                )
        return {"message": "Сеанс завершён"}

    @app.post("/v2/accounts/recovery")
    def recovery(body: EmailAction, request: Request):
        email = canonical_email(body.email)
        challenge(request, body.captcha_token, "recovery")
        limited(request, email, "recovery-email")
        with store.db() as db:
            row = db.execute(
                "SELECT * FROM accounts WHERE email=? AND verified=1", (email,)
            ).fetchone()
            value = store.action(db, row["id"], "reset") if row else None
        if value:
            send(email, "reset", value)
        return {"message": "Если аккаунт существует, письмо восстановления отправлено"}

    @app.post("/v2/accounts/reset")
    def reset(body: Reset, request: Request):
        limited(request)
        encoded = store.hasher.hash(body.password.get_secret_value())
        with store.db() as db:
            action = action_row(db, body.token, "reset")
            db.execute(
                "UPDATE accounts SET password=?,version=version+1 WHERE id=?",
                (encoded, action["account"]),
            )
            db.execute("DELETE FROM sessions WHERE account=?", (action["account"],))
            db.execute("DELETE FROM codes WHERE account=?", (action["account"],))
            db.execute("DELETE FROM actions WHERE account=?", (action["account"],))
            store.audit(db, action["account"], "password.reset")
        return {"message": "Пароль изменён. Войдите снова"}

    @app.post("/v2/accounts/email")
    def change_email(body: EmailChange, request: Request):
        account = authenticate(request)
        limited(request, account["email"], "email-change")
        email = canonical_email(body.email)
        if email not in config.emails:
            raise HTTPException(403, "Новый email ещё не добавлен в закрытый тест")
        with store.db() as db:
            user = db.execute("SELECT * FROM accounts WHERE id=?", (account["account"],)).fetchone()
            try:
                store.hasher.verify(user["password"], body.password.get_secret_value())
            except VerificationError:
                raise HTTPException(403, "Неверные данные подтверждения") from None
            if not verify_otp(db, user, body.otp):
                raise HTTPException(403, "Введите код двухфакторной защиты")
            if db.execute("SELECT 1 FROM accounts WHERE email=?", (email,)).fetchone():
                raise HTTPException(409, "Этот адрес недоступен")
            value = store.action(db, account["account"], "email", email)
        send(email, "email", value)
        return {"message": "Подтвердите новый email по ссылке из письма"}

    @app.post("/v2/accounts/email/confirm")
    def confirm_changed_email(body: Action, request: Request):
        limited(request)
        with store.db() as db:
            action = action_row(db, body.token, "email")
            if db.execute("SELECT 1 FROM accounts WHERE email=?", (action["payload"],)).fetchone():
                raise HTTPException(409, "Этот адрес уже недоступен")
            db.execute(
                "UPDATE accounts SET email=?,version=version+1 WHERE id=?",
                (action["payload"], action["account"]),
            )
            db.execute("DELETE FROM sessions WHERE account=?", (action["account"],))
            db.execute("DELETE FROM actions WHERE account=?", (action["account"],))
            db.execute("DELETE FROM codes WHERE account=?", (action["account"],))
            store.audit(db, action["account"], "email.changed")
        return {"message": "Email изменён. Войдите с новым адресом"}

    @app.post("/v2/mfa/setup")
    def setup_mfa(request: Request, body: Reauthenticate | None = None):
        account = authenticate(request)
        limited(request, account["email"], "mfa-setup")
        with store.db() as db:
            user = db.execute("SELECT * FROM accounts WHERE id=?", (account["account"],)).fetchone()
        try:
            store.hasher.verify(user["password"], body.password.get_secret_value() if body else "")
        except VerificationError:
            raise HTTPException(403, "Подтвердите текущий пароль перед настройкой защиты") from None
        secret = base64.b32encode(secrets.token_bytes(20)).decode()
        with store.db() as db:
            user = db.execute("SELECT * FROM accounts WHERE id=?", (account["account"],)).fetchone()
            if user["totp"] and not verify_otp(db, user, body.otp if body else ""):
                raise HTTPException(403, "Подтвердите старый аутентификатор или код восстановления")
            db.execute(
                "UPDATE accounts SET pending_totp=? WHERE id=?", (secret, account["account"])
            )
            store.action(db, account["account"], "mfa", ttl=900)
        from urllib.parse import quote

        import qrcode
        from qrcode.image.svg import SvgPathImage

        uri = (
            "otpauth://totp/CloudStorage:"
            + quote(account["email"], safe="")
            + "?"
            + urlencode({"secret": secret, "issuer": "CloudStorage"})
        )
        image = qrcode.make(uri, image_factory=SvgPathImage)
        return {
            "secret": secret,
            "uri": uri,
            "qr": "data:image/svg+xml;base64," + base64.b64encode(image.to_string()).decode(),
        }

    @app.post("/v2/mfa/confirm")
    def confirm_mfa(body: ConfirmMfa, request: Request):
        account = authenticate(request)
        with store.db() as db:
            row = db.execute(
                "SELECT pending_totp FROM accounts WHERE id=?", (account["account"],)
            ).fetchone()
            pending = db.execute(
                "SELECT 1 FROM actions WHERE account=? AND purpose=? AND expires>?",
                (account["account"], "mfa", now()),
            ).fetchone()
            if (
                not pending
                or not row[0]
                or not secrets.compare_digest(totp(row[0], now() // 30), body.code)
            ):
                raise HTTPException(400, "Неверный код")
            db.execute(
                "UPDATE accounts SET totp=pending_totp,pending_totp=NULL,last_totp=? WHERE id=?",
                (now() // 30, account["account"]),
            )
            codes = [token()[:16] for _ in range(10)]
            db.execute("DELETE FROM recovery WHERE account=?", (account["account"],))
            db.execute(
                "DELETE FROM actions WHERE account=? AND purpose='mfa'", (account["account"],)
            )
            db.executemany(
                "INSERT INTO recovery VALUES(?,?)",
                [(account["account"], digest(value)) for value in codes],
            )
            # A setup initiated in another stolen session must not leave it active.
            db.execute(
                "DELETE FROM sessions WHERE account=? AND hash!=?",
                (account["account"], account["hash"]),
            )
        return {"recovery_codes": codes}

    @app.post("/v2/oauth/authorize")
    def authorize(body: OAuthApproval, request: Request):
        account = authenticate(request)
        if not valid_redirect(body.client_id, body.redirect_uri):
            raise HTTPException(400, "Недопустимый адрес возврата")
        code = token()
        with store.db() as db:
            db.execute("DELETE FROM codes WHERE expires<?", (now(),))
            db.execute(
                "INSERT INTO codes VALUES(?,?,?,?,?,?)",
                (
                    digest(code),
                    account["account"],
                    body.client_id,
                    body.redirect_uri,
                    body.code_challenge,
                    now() + 120,
                ),
            )
        return {
            "redirect": body.redirect_uri + "?" + urlencode({"code": code, "state": body.state})
        }

    @app.post("/v2/oauth/token")
    def oauth_token(body: OAuthToken, request: Request):
        limited(request, purpose="token")
        with store.db() as db:
            if body.grant_type == "authorization_code":
                row = db.execute(
                    "SELECT * FROM codes WHERE hash=? AND expires>?", (digest(body.code), now())
                ).fetchone()
                if not row or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", body.code_verifier):
                    raise HTTPException(400, "Недействительный код")
                import hashlib

                if (
                    row["client"] != body.client_id
                    or row["redirect"] != body.redirect_uri
                    or not secrets.compare_digest(
                        row["challenge"], b64(hashlib.sha256(body.code_verifier.encode()).digest())
                    )
                ):
                    raise HTTPException(400, "Проверка PKCE не пройдена")
                db.execute("DELETE FROM codes WHERE hash=?", (row["hash"],))
                uid, device, absolute = (
                    row["account"],
                    body.client_id + "-" + token()[:12],
                    now() + 30 * 86400,
                )
            elif body.grant_type == "refresh_token":
                row = db.execute(
                    "SELECT s.* FROM sessions s JOIN accounts a ON a.id=s.account WHERE s.hash=? AND s.kind=? AND s.expires>? AND s.absolute_expires>? AND s.version=a.version",
                    (digest(body.refresh_token), "refresh", now(), now()),
                ).fetchone()
                if not row:
                    raise HTTPException(401, "Сеанс завершён")
                uid, device, absolute = row["account"], row["device"], row["absolute_expires"]
                db.execute("DELETE FROM sessions WHERE device=? AND account=?", (device, uid))
            else:
                raise HTTPException(400, "Неподдерживаемый тип входа")
            access = store.session(db, uid, device, "access", absolute)
            refresh = store.session(db, uid, device, "refresh", absolute)
        return {
            "access_token": access,
            "refresh_token": refresh,
            "token_type": "Bearer",
            "expires_in": 900,
        }

    @app.post("/v2/oauth/provider-session")
    def provider_session(request: Request):
        account = authenticate(request)
        if account["kind"] != "access":
            raise HTTPException(403, "Подключение доступно только из приложения")
        with store.db() as db:
            device = "android-files-" + account["device"]
            db.execute(
                "DELETE FROM sessions WHERE device=? AND account=?", (device, account["account"])
            )
            refresh = store.session(
                db, account["account"], device, "refresh", account["absolute_expires"]
            )
        return {"refresh_token": refresh}

    @app.post("/v2/servers", status_code=201)
    def enroll(body: ServerInput, request: Request):
        account = authenticate(request)
        if not account["totp"]:
            raise HTTPException(403, "Сначала включите двухфакторную защиту")
        if body.origin not in config.server_origins:
            raise HTTPException(403, "Адрес ещё не подготовлен службой подключения")
        if not config.enrollment_key:
            raise HTTPException(503, "Проверка владения сервером ещё не настроена")
        try:
            proof = verify_statement(body.proof, config.enrollment_key(body.origin))
            if (
                proof.get("purpose") != "server-enrollment"
                or proof.get("sub") != account["account"]
                or proof.get("origin") != body.origin
                or not now() - 120 < proof.get("iat", 0) <= now() + 30
            ):
                raise ValueError("Invalid ownership proof")
        except Exception:
            raise HTTPException(403, "Не удалось подтвердить владение сервером") from None
        sid, credential = token(), token()
        with store.db() as db:
            if db.execute(
                "SELECT 1 FROM servers WHERE url=? AND enabled=1", (body.origin,)
            ).fetchone():
                raise HTTPException(409, "Этот сервер уже привязан")
            db.execute(
                "INSERT INTO servers(id,owner,name,url,secret) VALUES(?,?,?,?,?)",
                (sid, account["account"], body.name.strip(), body.origin, digest(credential)),
            )
            db.execute(
                "INSERT INTO members VALUES(?,?,?,?,1,0)",
                (sid, account["account"], body.quota_gib * 1024**3, "write"),
            )
            store.audit(db, account["account"], "server.enrolled", sid)
        return {
            "id": sid,
            "server_secret": credential,
            "issuer": config.origin,
            "public_key": signing.public,
        }

    @app.post("/v2/servers/{sid}/heartbeat")
    def heartbeat(sid: str, body: Heartbeat, request: Request):
        value = request.headers.get("authorization", "").removeprefix("Bearer ")
        with store.db() as db:
            row = db.execute(
                "SELECT * FROM servers WHERE id=? AND secret=? AND enabled=1", (sid, digest(value))
            ).fetchone()
            if not row:
                raise HTTPException(403, "Сервер не привязан")
            db.execute(
                "UPDATE servers SET last_seen=?,ready=? WHERE id=?", (now(), int(body.ready), sid)
            )
            members = [
                dict(row)
                for row in db.execute(
                    "SELECT account,quota,permission,enabled,version FROM members WHERE server=?",
                    (sid,),
                )
            ]
        return {"members": members, "checked_at": now()}

    @app.get("/v2/servers")
    def list_servers(request: Request):
        account = authenticate(request)
        with store.db() as db:
            rows = db.execute(
                "SELECT s.*,m.quota,m.permission FROM servers s JOIN members m ON m.server=s.id WHERE m.account=? AND m.enabled=1 AND s.enabled=1",
                (account["account"],),
            ).fetchall()
        return {
            "servers": [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "url": row["url"],
                    "owner": row["owner"] == account["account"],
                    "online": row["last_seen"] > now() - 90,
                    "storage_ready": bool(row["ready"]),
                    "quota_bytes": row["quota"],
                    "permission": row["permission"],
                    "last_seen": row["last_seen"],
                }
                for row in rows
            ]
        }

    @app.post("/v2/servers/{sid}/migrations")
    def preserve_legacy_quota(sid: str, body: LegacyMigration, request: Request):
        value = request.headers.get("authorization", "").removeprefix("Bearer ")
        with store.db() as db:
            server = db.execute(
                "SELECT id FROM servers WHERE id=? AND secret=? AND enabled=1", (sid, digest(value))
            ).fetchone()
            member = db.execute(
                "SELECT * FROM members WHERE server=? AND account=? AND enabled=1",
                (sid, body.account),
            ).fetchone()
            if not server or not member:
                raise HTTPException(403, "Сервер или доступ участника не подтверждён")
            existing = db.execute(
                "SELECT * FROM migrations WHERE server=? AND (account=? OR local_user=?)",
                (sid, body.account, body.local_user),
            ).fetchone()
            if existing and (
                existing["account"] != body.account or existing["local_user"] != body.local_user
            ):
                raise HTTPException(409, "Прежний аккаунт уже связан с другим участником")
            if not existing:
                db.execute(
                    "INSERT INTO migrations VALUES(?,?,?)", (sid, body.account, body.local_user)
                )
                db.execute(
                    "UPDATE members SET quota=?,version=version+1 WHERE server=? AND account=?",
                    (body.quota_bytes, sid, body.account),
                )
                store.audit(db, body.account, "legacy.migrated", sid)
            current = db.execute(
                "SELECT quota,version,permission FROM members WHERE server=? AND account=?",
                (sid, body.account),
            ).fetchone()
        return dict(current)

    @app.post("/v2/servers/{sid}/invitations", status_code=201)
    def invite(sid: str, body: InviteInput, request: Request):
        account, _ = require_owner(request, sid)
        email = canonical_email(body.email)
        if email not in config.emails:
            raise HTTPException(403, "Email ещё не добавлен в закрытый тест")
        value = token()
        with store.db() as db:
            db.execute(
                "INSERT INTO invitations VALUES(?,?,?,?,?,?,0)",
                (
                    digest(value),
                    sid,
                    email,
                    body.quota_gib * 1024**3,
                    body.permission,
                    now() + 86400,
                ),
            )
            store.audit(db, account["account"], "invitation.created", sid)
        return {
            "invitation": value,
            "link": config.origin + "/account/#" + urlencode({"invite": value}),
            "expires_at": now() + 86400,
        }

    @app.get("/v2/invitations/{value}")
    def invitation(value: str, request: Request):
        account = authenticate(request)
        with store.db() as db:
            row = db.execute(
                "SELECT i.*,s.name,s.url,a.name AS owner_name FROM invitations i JOIN servers s ON s.id=i.server JOIN accounts a ON a.id=s.owner WHERE i.hash=? AND i.expires>? AND i.consumed=0 AND s.enabled=1",
                (digest(value), now()),
            ).fetchone()
        if not row or row["email"] != account["email"]:
            raise HTTPException(404, "Приглашение недоступно для этого аккаунта")
        return {
            key: row[key] for key in ["name", "url", "owner_name", "quota", "permission", "expires"]
        }

    @app.post("/v2/invitations/{value}/accept")
    def accept(value: str, request: Request):
        account = authenticate(request)
        with store.db() as db:
            row = db.execute(
                "SELECT i.*,s.last_seen,s.enabled FROM invitations i JOIN servers s ON s.id=i.server WHERE i.hash=? AND i.email=? AND i.expires>? AND i.consumed=0",
                (digest(value), account["email"], now()),
            ).fetchone()
            if not row or not row["enabled"]:
                raise HTTPException(404, "Приглашение недоступно")
            if row["last_seen"] <= now() - 90:
                raise HTTPException(
                    409, "Сервер не в сети. Приглашение сохранено, попробуйте позже"
                )
            if db.execute(
                "SELECT 1 FROM members WHERE server=? AND account=? AND enabled=1",
                (row["server"], account["account"]),
            ).fetchone():
                raise HTTPException(409, "У вас уже есть доступ к этому серверу")
            db.execute(
                "INSERT INTO members VALUES(?,?,?,?,1,0) ON CONFLICT(server,account) DO UPDATE SET quota=excluded.quota,permission=excluded.permission,enabled=1,version=members.version+1",
                (row["server"], account["account"], row["quota"], row["permission"]),
            )
            db.execute("UPDATE invitations SET consumed=1 WHERE hash=?", (row["hash"],))
            store.audit(db, account["account"], "invitation.accepted", row["server"])
        return {"message": "Сервер добавлен", "server_id": row["server"]}

    @app.delete("/v2/servers/{sid}/invitations/{invitation_hash}")
    def revoke_invite(sid: str, invitation_hash: str, request: Request):
        require_owner(request, sid)
        with store.db() as db:
            db.execute(
                "UPDATE invitations SET consumed=1 WHERE server=? AND hash=?",
                (sid, invitation_hash),
            )
        return {"message": "Приглашение отозвано"}

    @app.delete("/v2/servers/{sid}/members/{uid}")
    def revoke_member(sid: str, uid: str, request: Request):
        account, _ = require_owner(request, sid)
        if uid == account["account"]:
            raise HTTPException(400, "Нельзя отозвать владельца")
        with store.db() as db:
            db.execute(
                "UPDATE members SET enabled=0,version=version+1 WHERE server=? AND account=?",
                (sid, uid),
            )
            store.audit(db, account["account"], "member.revoked", uid)
        return {"message": "Доступ отозван; файлы сохранены"}

    @app.get("/v2/servers/{sid}/ticket")
    @app.post("/v2/servers/{sid}/ticket")
    def storage_ticket(sid: str, request: Request):
        account = authenticate(request)
        with store.db() as db:
            row = db.execute(
                "SELECT m.*,s.url,s.last_seen,s.enabled AS server_enabled FROM members m JOIN servers s ON s.id=m.server WHERE m.server=? AND m.account=? AND m.enabled=1",
                (sid, account["account"]),
            ).fetchone()
        if not row or not row["server_enabled"]:
            raise HTTPException(403, "Нет доступа к серверу")
        if row["last_seen"] <= now() - 90:
            raise HTTPException(503, "Сервер не в сети")
        body = {
            "iss": config.origin,
            "aud": sid,
            "sub": account["account"],
            "purpose": "storage-session",
            "iat": now(),
            "exp": min(now() + 900, account["expires"]),
            "jti": token(),
            "quota": row["quota"],
            "permission": row["permission"],
            "membership_version": row["version"],
            "device": account["device"],
        }
        return {"ticket": signing.sign(body), "server_url": row["url"], "expires_at": body["exp"]}

    @app.get("/v2/servers/{sid}/members")
    def list_members(sid: str, request: Request):
        require_owner(request, sid)
        with store.db() as db:
            rows = db.execute(
                "SELECT m.account,m.quota,m.permission,m.enabled,a.email,a.name FROM members m JOIN accounts a ON a.id=m.account WHERE m.server=?",
                (sid,),
            ).fetchall()
            invites = db.execute(
                "SELECT hash,email,quota,permission,expires FROM invitations WHERE server=? AND consumed=0 AND expires>?",
                (sid, now()),
            ).fetchall()
        return {
            "members": [dict(row) for row in rows],
            "invitations": [dict(row) for row in invites],
        }

    @app.patch("/v2/servers/{sid}/members/{uid}")
    def update_member(sid: str, uid: str, body: InviteInput, request: Request):
        require_owner(request, sid)
        with store.db() as db:
            changed = db.execute(
                "UPDATE members SET quota=?,permission=?,version=version+1 WHERE server=? AND account=?",
                (body.quota_gib * 1024**3, body.permission, sid, uid),
            )
            if not changed.rowcount:
                raise HTTPException(404, "Участник не найден")
        return {"message": "Права обновлены"}

    @app.api_route(
        "/v2/storage/{sid}/{path:path}", methods=["GET", "POST", "PATCH", "PUT", "DELETE"]
    )
    async def files(sid: str, path: str, request: Request):
        # A browser can never select an arbitrary upstream or an admin route.
        import http.client

        from fastapi.responses import StreamingResponse

        if not re.fullmatch(
            r"(spaces(?:/[^?#]*)?|uploads/[^?#]*|public/shares/[^?#]*)", path
        ) or ".." in path.split("/"):
            raise HTTPException(404)
        grant = storage_ticket(sid, request)
        target = urlsplit(grant["server_url"])
        if grant["server_url"] not in config.server_origins:
            raise HTTPException(403)
        # This route accepts bounded JSON. File chunks go directly to the Worker
        # streaming proxy, not through this JSON/body-limited identity process.
        if request.headers.get("content-type", "").startswith("application/octet-stream"):
            raise HTTPException(413, "Передавайте части файла через потоковый шлюз")
        connection = http.client.HTTPSConnection(target.hostname, target.port, timeout=30)
        headers = {"Authorization": "Bearer csi_" + grant["ticket"]}
        for name in ["content-type", "range", "upload-offset", "if-match"]:
            if request.headers.get(name):
                headers[name] = request.headers[name]
        route = "/v1/" + path + ("?" + request.url.query if request.url.query else "")
        try:
            connection.request(request.method, route, body=await request.body(), headers=headers)
            upstream = connection.getresponse()
        except OSError:
            connection.close()
            raise HTTPException(503, "Сервер файлов не отвечает") from None

        def stream():
            try:
                while chunk := upstream.read(65536):
                    yield chunk
            finally:
                connection.close()

        output = {
            key: value
            for key, value in upstream.getheaders()
            if key.lower()
            in {
                "content-type",
                "content-length",
                "content-range",
                "content-disposition",
                "accept-ranges",
                "etag",
            }
        }
        return StreamingResponse(stream(), status_code=upstream.status, headers=output)

    @app.get("/account/")
    def account_page():
        return FileResponse(ASSETS / "index.html")

    @app.get("/account/{asset}")
    def account_asset(asset: str):
        if asset not in {"app.js", "app.css"}:
            raise HTTPException(404)
        return FileResponse(ASSETS / asset)

    @app.get("/account/hash/{asset}")
    def hash_asset(asset: str):
        if asset not in {"sha2.js", "_md.js", "_u64.js", "utils.js", "LICENSE.txt"}:
            raise HTTPException(404)
        return FileResponse(ASSETS / "hash" / asset)

    return app
