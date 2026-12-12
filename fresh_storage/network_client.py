"""Per-install identity, signed pairing and DPAPI-protected zrok profiles."""

import base64
import hashlib
import io
import json
import os
import secrets
import tempfile
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .control import atomic_json


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def verified(envelope, public):
    payload = envelope["payload"]
    Ed25519PublicKey.from_public_bytes(base64.b64decode(public, validate=True)).verify(
        base64.b64decode(envelope["signature"], validate=True), payload.encode()
    )
    return json.loads(base64.b64decode(payload, validate=True))


def protected_write(path, data):
    if os.name == "nt":
        import win32crypt

        data = b"DPAPI1" + win32crypt.CryptProtectData(
            data, "Cloud Storage installation", None, None, None, 1
        )
    else:
        data = b"PRIVATE1" + data
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
    try:
        with os.fdopen(
            os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def protected_read(path):
    data = path.read_bytes()
    if data.startswith(b"DPAPI1") and os.name == "nt":
        import win32crypt

        return win32crypt.CryptUnprotectData(data[6:], None, None, None, 1)[1]
    if data.startswith(b"PRIVATE1") and os.name != "nt":
        return data[8:]
    raise ValueError("Не удалось открыть ключи этой установки")


class NetworkUnavailable(RuntimeError):
    def __init__(self, status=None):
        self.status = status
        detail = {
            403: "Привязка отклонена или отозвана",
            409: "Подключение требует сверки оператором",
            429: "Слишком много запросов; повторите позже",
        }.get(status, "Сервис подключения временно недоступен")
        super().__init__(detail)


class NetworkClient:
    def __init__(self, state, transport=None, private_lab=False):
        self.folder = Path(state) / ".server" / "network"
        self.transport, self.private_lab = transport, private_lab
        self.descriptor_path = self.folder / "service.json"
        self.builtin_descriptor = Path(__file__).with_name("network-service.json")
        self.key_path = self.folder / "installation.key"
        self.binding_path = self.folder / "binding.private"
        self.profile_path = self.folder / "zrok-profile.private"

    def service(self):
        from .network_hub import endpoint

        source = self.descriptor_path if self.descriptor_path.exists() else self.builtin_descriptor
        value = json.loads(source.read_text(encoding="utf-8-sig"))
        value["origin"] = endpoint(value["origin"], private=self.private_lab)
        public = base64.b64decode(value["public_key"], validate=True)
        if len(public) != 32 or value.get("format") != 1:
            raise ValueError("Неверное описание управляющего сервиса")
        return value

    def configure(self, descriptor):
        # Operator-distributed descriptor; replacing trust requires an explicit owner action.
        if self.binding_path.exists():
            raise ValueError("Сначала отзовите прежнюю привязку через кабинет")
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        old = self.descriptor_path.read_bytes() if self.descriptor_path.exists() else None
        atomic_json(self.descriptor_path, descriptor)
        try:
            self.service()
        except Exception:
            if old is None:
                self.descriptor_path.unlink()
            else:
                self.descriptor_path.write_bytes(old)
            raise

    def key(self):
        if not self.key_path.exists():
            protected_write(self.key_path, os.urandom(32))
        return Ed25519PrivateKey.from_private_bytes(protected_read(self.key_path))

    def proof(self, path, **values):
        key = self.key()
        public = base64.b64encode(
            key.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
        ).decode()
        body = {
            "public_key": public,
            "timestamp": int(time.time()),
            "nonce": secrets.token_hex(16),
            **values,
        }
        return body | {
            "signature": base64.b64encode(
                key.sign(canonical({"path": path, "body": body}))
            ).decode()
        }

    @property
    def ident(self):
        return hashlib.sha256(
            self.key()
            .public_key()
            .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        ).hexdigest()

    def request(self, path, **values):
        service = self.service()
        try:
            with httpx.Client(
                transport=self.transport, timeout=70, follow_redirects=False, trust_env=False
            ) as client:
                response = client.post(service["origin"] + path, json=self.proof(path, **values))
                if response.status_code != 200:
                    raise NetworkUnavailable(response.status_code)
                if len(response.content) > 1024**2:
                    raise ValueError()
                return response.json()
        except (httpx.HTTPError, ValueError):
            raise NetworkUnavailable() from None

    def pair(self, port, name="Cloud Storage"):
        result = self.request("/api/network/pair", port=port, name=name)
        # Only display the trusted origin, never an arbitrary redirect from a response.
        if result.get("status") == "pending":
            result["verification_url"] = self.service()["origin"]
        atomic_json(self.folder / "pairing.json", result)
        return result

    def poll(self):
        envelope = self.request("/api/network/binding")
        if envelope.get("status") == "pending":
            return False
        service = self.service()
        try:
            value = verified(envelope, service["public_key"])
            if (
                value["installation"] != self.ident
                or value["api"] != service["origin"]
                or abs(time.time() - value["issued_at"]) > 300
            ):
                raise ValueError()
            # Validate the zrok names and endpoint using its existing validation rules.
            from .zrok import NAME, NAMESPACE

            if (
                not NAME.fullmatch(value["name"])
                or not NAMESPACE.fullmatch(value["namespace"])
                or len(value["token"]) != 43
            ):
                raise ValueError()
        except Exception:
            raise ValueError("Ответ сервиса подключения не прошёл проверку подписи") from None
        protected_write(self.binding_path, canonical(value))
        return True

    def binding(self):
        return json.loads(protected_read(self.binding_path))

    def snapshot(self):
        if self.binding_path.exists():
            value = self.binding()
            return {"status": "linked", "url": value["url"], "installation": value["installation"]}
        if self.descriptor_path.exists() or self.builtin_descriptor.exists():
            result = {"status": "ready", "origin": self.service()["origin"]}
            if (self.folder / "pairing.json").exists():
                result.update(json.loads((self.folder / "pairing.json").read_text()))
            return result
        return {"status": "not_configured"}

    @contextmanager
    def native_profile(self):
        # zrok requires plaintext identity files while running. They exist only in this
        # private temporary directory; the persistent copy uses user-bound Windows DPAPI.
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix="native-", dir=self.folder) as temporary:
            root = Path(temporary)
            if self.profile_path.exists():
                with zipfile.ZipFile(io.BytesIO(protected_read(self.profile_path))) as archive:
                    for entry in archive.infolist():
                        target = (root / entry.filename).resolve()
                        if not target.is_relative_to(root.resolve()) or entry.file_size > 1024**2:
                            raise ValueError("Повреждён профиль подключения")
                    archive.extractall(root)
            try:
                yield root
            finally:
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                    for path in sorted(root.rglob("*")):
                        if path.is_file() and not path.is_symlink():
                            archive.write(path, path.relative_to(root).as_posix())
                if (root / ".zrok2" / "environment.json").exists():
                    protected_write(self.profile_path, buffer.getvalue())

    def apply(self, zrok):
        value = self.binding()
        zrok.install()
        zrok.save(True, value["api"], value["namespace"], value["name"])
        if not self.profile_path.exists():
            zrok.enable(value["token"])
        return value["url"]

    def heartbeat(self, mode, online=True):
        return self.request("/api/network/heartbeat", access_mode=mode, online=online)


def accept_login(settings, accounts, envelope):
    """Redeem a short-lived audience-bound central login once, then use local ACLs."""
    from fastapi import HTTPException

    from .database import now

    client = NetworkClient(settings.directory)
    try:
        value = verified(envelope, client.service()["public_key"])
        binding = client.binding()
        if (
            value["purpose"] != "server-login"
            or value["audience"] != binding["installation"]
            or not 0 < value["expires"] - time.time() <= 90
            or len(value["nonce"]) != 32
        ):
            raise ValueError()
        from .accounts import email_address

        email = email_address(value["email"])
        subject = value["user"]
        if len(subject) != 32 or any(c not in "0123456789abcdef" for c in subject):
            raise ValueError()
    except Exception:
        raise HTTPException(403, "Ссылка входа истекла или предназначена другому серверу") from None
    with accounts.db.transaction() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS network_logins(nonce TEXT PRIMARY KEY, expires INTEGER NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS network_users(subject TEXT PRIMARY KEY, user TEXT NOT NULL REFERENCES users(id))"
        )
        db.execute("DELETE FROM network_logins WHERE expires<?", (now(),))
        try:
            db.execute("INSERT INTO network_logins VALUES(?,?)", (value["nonce"], value["expires"]))
        except Exception:
            raise HTTPException(403, "Ссылка входа уже использована") from None
        mapped = db.execute(
            "SELECT u.* FROM users u JOIN network_users n ON n.user=u.id WHERE n.subject=?",
            (subject,),
        ).fetchone()
        if not mapped:
            # Never merge a central identity into a local email account implicitly.
            if db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
                raise HTTPException(
                    409,
                    "На сервере уже есть локальный аккаунт с этой почтой. Войдите в него обычным способом",
                )
            user_id = secrets.token_hex(16)
            db.execute(
                "INSERT INTO users(id,email,password,verified,enabled,created,approved) VALUES(?,?,?,1,1,?,?)",
                (
                    user_id,
                    email,
                    accounts.dummy,
                    now(),
                    int(settings.access_mode == "open" or value.get("owner") is True),
                ),
            )
            db.execute("INSERT INTO network_users VALUES(?,?)", (subject, user_id))
            mapped = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        user = dict(mapped)
    if not user["enabled"]:
        raise HTTPException(403, "Доступ к серверу отключён владельцем")
    if not user["approved"]:
        from fastapi.responses import JSONResponse

        return JSONResponse(
            {
                "pending": True,
                "message": "Запрос отправлен владельцу сервера. После одобрения снова выберите сервер на общем сайте",
            }
        )
    return accounts.session(user["id"])
