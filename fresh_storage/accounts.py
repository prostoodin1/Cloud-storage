import asyncio
import hashlib
import logging
import re
import secrets
import uuid
from email.headerregistry import Address

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .database import now, opaque

COOKIE = "fresh_storage_session"
LOG = logging.getLogger("fresh_storage")


def digest(value: str):
    return hashlib.sha256(value.encode()).hexdigest()


def email_address(value: str):
    value = value.strip().casefold()
    if len(value) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
        raise HTTPException(422, "Введите корректный email")
    try:
        parsed = Address(addr_spec=value)
        if not parsed.username or "." not in parsed.domain:
            raise ValueError()
    except ValueError:
        raise HTTPException(422, "Введите корректный email") from None
    return value


class Accounts:
    def __init__(self, database, settings, mailer):
        self.db, self.settings, self.mailer = database, settings, mailer
        self.hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1)
        self.dummy = self.hasher.hash(opaque())
        self.hash_slots = asyncio.Semaphore(4)

    def rate(self, key, maximum, seconds):
        if not self.db.limit(key, maximum, seconds):
            raise HTTPException(
                429, "Слишком много попыток. Попробуйте позже", headers={"Retry-After": "600"}
            )

    def source(self, request):
        return request.client.host if request.client else "unknown"

    def current(self, request: Request):
        token = request.cookies.get(COOKIE, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise HTTPException(401, "Войдите в аккаунт")
        with self.db.connect() as db:
            user = db.execute(
                "SELECT u.id,u.email,s.csrf,s.hash FROM sessions s JOIN users u ON u.id=s.user WHERE s.hash=? AND s.expires>? AND u.verified=1 AND u.enabled=1 AND u.approved=1",
                (digest(token), now()),
            ).fetchone()
        if not user:
            raise HTTPException(401, "Сеанс завершён. Войдите снова")
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if not secrets.compare_digest(
                request.headers.get("X-CSRF-Token", "").encode("utf-8"),
                user["csrf"].encode("utf-8"),
            ):
                raise HTTPException(403, "Обновите страницу и повторите действие")
        return dict(user)

    def session(self, user_id, remember=True, expected_password=None):
        token, csrf = opaque(), opaque()
        ttl = (self.settings.session_days if remember else 1) * 86400
        with self.db.transaction() as db:
            user = db.execute(
                "SELECT id,email,password,verified,enabled,approved FROM users WHERE id=?",
                (user_id,),
            ).fetchone()
            if (
                not user
                or not user["verified"]
                or not user["enabled"]
                or not user["approved"]
                or (expected_password is not None and user["password"] != expected_password)
            ):
                raise HTTPException(401, "Данные входа изменились. Войдите снова")
            db.execute("DELETE FROM sessions WHERE expires<=?", (now(),))
            db.execute(
                "INSERT INTO sessions VALUES(?,?,?,?)", (digest(token), user_id, csrf, now() + ttl)
            )
        response = JSONResponse({"user": {"id": user["id"], "email": user["email"]}, "csrf": csrf})
        response.set_cookie(
            COOKIE,
            token,
            max_age=ttl if remember else None,
            httponly=True,
            secure=self.settings.secure_cookie,
            samesite="lax",
            path="/",
        )
        return response

    def action(self, user, purpose):
        value = opaque()
        ttl = 86400 if purpose == "verify" else 3600
        with self.db.transaction() as db:
            db.execute("DELETE FROM actions WHERE user=? AND purpose=?", (user, purpose))
            db.execute(
                "INSERT INTO actions VALUES(?,?,?,?)", (digest(value), user, purpose, now() + ttl)
            )
        return value

    async def deliver(self, user, email, purpose):
        self.rate("mail/global", 100, 86400)
        self.rate("mail/" + digest(email), 10, 86400)
        value = self.action(user, purpose)
        path = "/verify" if purpose == "verify" else "/reset"
        link = self.settings.origin + path + "#token=" + value
        try:
            await asyncio.to_thread(self.mailer.send, email, purpose, link)
        except Exception:
            # Never log a mail body, credential, verification link or SMTP transcript.
            LOG.error("Mail delivery failed; check the SMTP configuration")
            raise HTTPException(
                503, "Письмо пока не удалось отправить. Повторите попытку позже"
            ) from None

    async def register(self, email, password, request):
        if not self.settings.signup:
            raise HTTPException(403, "Регистрация временно закрыта владельцем сервера")
        email = email_address(email)
        self.rate("register/ip/" + self.source(request), 10, 600)
        self.rate("register/email/" + digest(email), 5, 600)
        async with self.hash_slots:
            encoded = await asyncio.to_thread(self.hasher.hash, password)
        with self.db.transaction() as db:
            user = db.execute("SELECT id,verified FROM users WHERE email=?", (email,)).fetchone()
            if user and user["verified"]:
                return {
                    "message": "Если адрес можно зарегистрировать, на него отправлено письмо. Если аккаунт уже есть — войдите или восстановите пароль."
                }
            user_id = user["id"] if user else uuid.uuid4().hex
            if user:
                db.execute("UPDATE users SET password=? WHERE id=?", (encoded, user_id))
            else:
                db.execute(
                    "INSERT INTO users(id,email,password,created,approved) VALUES(?,?,?,?,?)",
                    (user_id, email, encoded, now(), int(self.settings.access_mode == "open")),
                )
        await self.deliver(user_id, email, "verify")
        return {
            "message": "Проверьте почту и откройте ссылку подтверждения. После этого появится ваша папка."
        }

    async def login(self, email, password, remember, request):
        email = email_address(email)
        self.rate("login/ip/" + self.source(request), 30, 600)
        self.rate("login/email/" + digest(email), 10, 600)
        with self.db.connect() as db:
            user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        try:
            async with self.hash_slots:
                await asyncio.to_thread(
                    self.hasher.verify, user["password"] if user else self.dummy, password
                )
        except VerificationError:
            raise HTTPException(401, "Неверный email или пароль") from None
        if not user or not user["enabled"]:
            raise HTTPException(401, "Неверный email или пароль")
        if not user["verified"]:
            raise HTTPException(403, "Сначала подтвердите почту по письму")
        if not user["approved"]:
            raise HTTPException(
                403, "Запрос отправлен владельцу сервера. Дождитесь разрешения на вход"
            )
        return self.session(user["id"], remember, expected_password=user["password"])

    async def verify(self, value, password):
        with self.db.connect() as db:
            if not db.execute(
                "SELECT 1 FROM actions WHERE hash=? AND purpose='verify' AND expires>?",
                (digest(value), now()),
            ).fetchone():
                raise HTTPException(
                    400, "Ссылка истекла или уже использована. Запросите новое письмо"
                )
        async with self.hash_slots:
            encoded = await asyncio.to_thread(self.hasher.hash, password)
        with self.db.transaction() as db:
            action = db.execute(
                "SELECT * FROM actions WHERE hash=? AND purpose='verify' AND expires>?",
                (digest(value), now()),
            ).fetchone()
            if not action:
                raise HTTPException(
                    400, "Ссылка истекла или уже использована. Запросите новое письмо"
                )
            user_id = action["user"]
            if not db.execute(
                "UPDATE users SET verified=1,password=? WHERE id=? AND enabled=1",
                (encoded, user_id),
            ).rowcount:
                raise HTTPException(400, "Аккаунт недоступен")
            db.execute("DELETE FROM sessions WHERE user=?", (user_id,))
            db.execute("DELETE FROM actions WHERE user=? AND purpose='verify'", (user_id,))
        with self.db.connect() as db:
            approved = db.execute("SELECT approved FROM users WHERE id=?", (user_id,)).fetchone()[0]
        if not approved:
            return JSONResponse(
                {
                    "pending": True,
                    "message": "Почта подтверждена. Запрос отправлен владельцу сервера. После одобрения войдите с вашим паролем",
                }
            )
        return self.session(user_id)

    async def resend(self, email, purpose, request):
        email = email_address(email)
        self.rate(purpose + "/ip/" + self.source(request), 10, 600)
        self.rate(purpose + "/email/" + digest(email), 5, 600)
        with self.db.connect() as db:
            user = db.execute(
                "SELECT id,verified FROM users WHERE email=? AND enabled=1", (email,)
            ).fetchone()
        if user and (
            (purpose == "verify" and not user["verified"])
            or (purpose == "reset" and user["verified"])
        ):
            await self.deliver(user["id"], email, purpose)
        return {
            "message": "Если для адреса доступно это действие, письмо отправлено. Проверьте также папку «Спам»."
        }

    async def reset(self, value, password):
        with self.db.connect() as db:
            if not db.execute(
                "SELECT 1 FROM actions WHERE hash=? AND purpose='reset' AND expires>?",
                (digest(value), now()),
            ).fetchone():
                raise HTTPException(400, "Ссылка истекла или уже использована")
        async with self.hash_slots:
            encoded = await asyncio.to_thread(self.hasher.hash, password)
        with self.db.transaction() as db:
            action = db.execute(
                "SELECT * FROM actions WHERE hash=? AND purpose='reset' AND expires>?",
                (digest(value), now()),
            ).fetchone()
            if not action:
                raise HTTPException(400, "Ссылка истекла или уже использована")
            db.execute(
                "UPDATE users SET password=? WHERE id=? AND enabled=1", (encoded, action["user"])
            )
            db.execute("DELETE FROM sessions WHERE user=?", (action["user"],))
            db.execute("DELETE FROM actions WHERE user=?", (action["user"],))
        response = JSONResponse({"message": "Пароль изменён. Войдите с новым паролем"})
        response.delete_cookie(COOKIE, path="/")
        return response

    def logout(self, request):
        user = self.current(request)
        with self.db.transaction() as db:
            db.execute("DELETE FROM sessions WHERE hash=?", (user["hash"],))
        response = JSONResponse({"message": "Вы вышли из аккаунта"})
        response.delete_cookie(COOKIE, path="/")
        return response
