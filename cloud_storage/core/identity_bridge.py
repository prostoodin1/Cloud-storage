"""Opt-in identity adapter; local accounts and data remain authoritative.

Tickets cannot be exchanged for the old unlimited device credential. They are
checked on every request and stay limited to 15 minutes, including offline use.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid

from fastapi import HTTPException

from cloud_storage.core.repository import utc_text
from cloud_storage.identity.crypto import verify_ticket


class IdentityBridge:
    def __init__(self, runtime):
        self.runtime = runtime
        from cloud_storage.core.network_publisher import MembershipStore

        self.store = MembershipStore(runtime.config.data_directory / "identity-link.bin")
        persisted = self.store.load()
        self.issuer = os.environ.get(
            "CLOUD_STORAGE_IDENTITY_ORIGIN", persisted.get("issuer", "")
        ).rstrip("/")
        self.server = os.environ.get("CLOUD_STORAGE_IDENTITY_SERVER_ID", persisted.get("id", ""))
        self.public = os.environ.get(
            "CLOUD_STORAGE_IDENTITY_PUBLIC_KEY", persisted.get("public_key", "")
        )
        self.secret = os.environ.get(
            "CLOUD_STORAGE_IDENTITY_SERVER_SECRET", persisted.get("server_secret", "")
        )
        self.storage_root = persisted.get("storage_root_id")
        self.lock = threading.Lock()
        self.last_sync = 0
        self.stop = threading.Event()
        self.started = False
        with runtime.database.transaction() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS identity_accounts(subject TEXT PRIMARY KEY,user_id TEXT NOT NULL UNIQUE);
            CREATE TABLE IF NOT EXISTS identity_members(subject TEXT PRIMARY KEY,quota INTEGER,permission TEXT,enabled INTEGER,version INTEGER);
            """)

    def start(self):
        if not self.enabled or self.started:
            return
        self.started = True

        def loop():
            while not self.stop.is_set():
                with self.lock:
                    self.sync()
                self.stop.wait(30)

        threading.Thread(target=loop, name="identity-heartbeat", daemon=True).start()

    def configure(self, body):
        from cloud_storage.client.identity import IDENTITY_ORIGIN
        from cloud_storage.identity.crypto import unb64

        if body["issuer"] != IDENTITY_ORIGIN or len(unb64(body["public_key"])) != 32:
            raise HTTPException(422, "Неизвестная служба аккаунтов")
        with self.lock:
            if self.server and self.server != body["id"]:
                raise HTTPException(
                    409, "Сервер уже привязан. Сначала подтвердите перенос у владельца"
                )
            self.store.save(body)
            self.storage_root = body.get("storage_root_id")
            self.issuer, self.server, self.public, self.secret = (
                body["issuer"],
                body["id"],
                body["public_key"],
                body["server_secret"],
            )
        self.start()
        return {"enabled": self.enabled, "server_id": self.server}

    @property
    def enabled(self):
        return bool(
            self.issuer.startswith("https://") and self.server and self.public and self.secret
        )

    def sync(self):
        if time.monotonic() - self.last_sync < 60:
            return
        try:
            body = json.dumps({"ready": self.storage_ready()}).encode()
            import http.client
            from urllib.parse import urlsplit

            origin = urlsplit(self.issuer)
            connection = http.client.HTTPSConnection(origin.hostname, origin.port, timeout=5)
            try:
                connection.request(
                    "POST",
                    "/v2/servers/" + self.server + "/heartbeat",
                    body=body,
                    headers={
                        "Authorization": "Bearer " + self.secret,
                        "Content-Type": "application/json",
                    },
                )
                response = connection.getresponse()
                if response.status != 200:
                    raise ValueError("Identity connection failed")
                payload = json.loads(response.read(1024 * 1024))
            finally:
                connection.close()
            with self.runtime.database.transaction() as db:
                # This is a complete snapshot, not an additive permissions merge.
                db.execute("UPDATE identity_members SET enabled=0")
                for row in payload["members"]:
                    db.execute(
                        "INSERT INTO identity_members VALUES(?,?,?,?,?) ON CONFLICT(subject) DO UPDATE SET quota=excluded.quota,permission=excluded.permission,enabled=excluded.enabled,version=excluded.version",
                        (
                            row["account"],
                            row["quota"],
                            row["permission"],
                            row["enabled"],
                            row["version"],
                        ),
                    )
            self.last_sync = time.monotonic()
        except (OSError, ValueError, KeyError):
            # Previously issued tickets still expire; no indefinite offline lease.
            self.last_sync = time.monotonic() - 50

    def authenticate(self, request, value):
        if not self.enabled:
            raise HTTPException(503, "Единый вход ещё не настроен на этом сервере")
        if request.url.path.startswith("/v1/mobile/admin/"):
            raise HTTPException(
                403, "Управление сервером выполняется отдельно от файлового доступа"
            )
        try:
            body = verify_ticket(
                value.removeprefix("csi_"), self.public, self.issuer, self.server, int(time.time())
            )
            if (
                body["permission"] not in {"read", "write"}
                or not 1024**3 <= body["quota"] <= 2**63 - 1
            ):
                raise ValueError("Invalid permissions")
        except Exception as exc:
            raise HTTPException(401, "Сеанс Cloud Storage завершён") from exc
        with self.lock:
            self.sync()
            with self.runtime.database.connection() as db:
                member = db.execute(
                    "SELECT * FROM identity_members WHERE subject=?", (body["sub"],)
                ).fetchone()
                linked = db.execute(
                    "SELECT user_id FROM identity_accounts WHERE subject=?", (body["sub"],)
                ).fetchone()
            if member and (
                not member["enabled"] or member["version"] != body["membership_version"]
            ):
                raise HTTPException(403, "Доступ к серверу изменён или отозван")
            permission = member["permission"] if member else body["permission"]
            request.state.identity_permission = permission
            if request.method == "PATCH" and request.url.path == "/v1/account":
                raise HTTPException(
                    403, "Email и пароль единого аккаунта меняются в личном кабинете Cloud Storage"
                )
            quota = min(member["quota"], body["quota"]) if member else body["quota"]
            if permission == "read" and request.method not in {"GET", "HEAD"}:
                raise HTTPException(403, "Доступ только для чтения")
            if linked:
                user = self.runtime.repository.get_user(linked["user_id"])
                if not user.enabled:
                    raise HTTPException(403, "Доступ отозван владельцем")
            else:
                # Never match by email/name, and never assign administrator rights.
                username = "id_" + hashlib.sha256(body["sub"].encode()).hexdigest()[:24]
                user, _ = self.runtime.repository.create_user(
                    username, "Cloud Storage", quota, primary_storage_root_id=self.storage_root
                )
                with self.runtime.database.transaction() as db:
                    db.execute("INSERT INTO identity_accounts VALUES(?,?)", (body["sub"], user.id))
            with self.runtime.database.transaction() as db:
                db.execute("UPDATE users SET quota_bytes=? WHERE id=?", (quota, user.id))
                db.execute(
                    "UPDATE spaces SET quota_bytes=? WHERE owner_user_id=? AND kind='personal'",
                    (quota, user.id),
                )
                did = str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        self.issuer
                        + "/"
                        + self.server
                        + "/"
                        + body["sub"]
                        + "/"
                        + body.get("device", "identity"),
                    )
                )
                if not db.execute("SELECT 1 FROM devices WHERE id=?", (did,)).fetchone():
                    db.execute(
                        "INSERT INTO devices(id,user_id,name,platform,token_hash,status,created_at,approved_at) VALUES(?,?,?,?,?,'trusted',?,?)",
                        (
                            did,
                            user.id,
                            "Единый аккаунт",
                            "Identity",
                            self.runtime.repository.credentials.device_token_hash(
                                self.runtime.repository.credentials.generate_device_token()
                            ),
                            utc_text(),
                            utc_text(),
                        ),
                    )
            device = self.runtime.repository.get_device(did)
            if device.status != "trusted":
                raise HTTPException(403, "Устройство отозвано владельцем")
            return device

    def link_legacy(self, subject, username, password):
        """Called only after both a valid identity ticket and old password proof."""
        user = self.runtime.repository.authenticate_user_password(username, password)
        with self.lock:
            with self.runtime.database.connection() as db:
                existing = db.execute(
                    "SELECT * FROM identity_accounts WHERE subject=? OR user_id=?",
                    (subject, user.id),
                ).fetchone()
            if existing and (existing["subject"] != subject or existing["user_id"] != user.id):
                raise HTTPException(409, "Аккаунт уже связан. Автоматическое объединение запрещено")
            grant = self.report_migration(subject, user.id, user.quota_bytes)
            with self.runtime.database.transaction() as db:
                db.execute(
                    "INSERT OR IGNORE INTO identity_accounts VALUES(?,?)", (subject, user.id)
                )
                db.execute(
                    "INSERT INTO identity_members VALUES(?,?,?,1,?) ON CONFLICT(subject) DO UPDATE SET quota=excluded.quota,permission=excluded.permission,enabled=1,version=excluded.version",
                    (subject, grant["quota"], grant["permission"], grant["version"]),
                )
        return user.id

    def report_migration(self, subject, user_id, quota):
        import http.client
        from urllib.parse import urlsplit

        if not self.enabled:
            raise HTTPException(503, "Сначала привяжите сервер к единому аккаунту")
        origin = urlsplit(self.issuer)
        connection = http.client.HTTPSConnection(origin.hostname, origin.port, timeout=10)
        try:
            connection.request(
                "POST",
                "/v2/servers/" + self.server + "/migrations",
                body=json.dumps(
                    {"account": subject, "local_user": user_id, "quota_bytes": quota}
                ).encode(),
                headers={
                    "Authorization": "Bearer " + self.secret,
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            data = json.loads(response.read(16384))
            if response.status != 200:
                raise HTTPException(
                    response.status, data.get("detail", "Не удалось подтвердить перенос аккаунта")
                )
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("quota"), int)
                or data["quota"] < 1
                or data.get("permission") not in {"read", "write"}
                or not isinstance(data.get("version"), int)
            ):
                raise ValueError("Invalid migration grant")
            return data
        except (OSError, ValueError, http.client.HTTPException):
            raise HTTPException(
                503, "Служба аккаунтов недоступна. Прежний аккаунт не изменён"
            ) from None
        finally:
            connection.close()

    def storage_ready(self):
        state = self.runtime.storage.storage_readiness()
        if self.storage_root:
            return any(row["id"] == self.storage_root and row["ready"] for row in state["roots"])
        return bool(state["ready"])
