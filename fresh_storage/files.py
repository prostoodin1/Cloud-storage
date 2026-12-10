import asyncio
import base64
import hashlib
import hmac
import logging
import os
import re
import sqlite3
import threading
import unicodedata
import uuid
from contextlib import contextmanager
from weakref import WeakValueDictionary

from fastapi import HTTPException

from .database import now
from .volumes import VolumeError, VolumePool

LOG = logging.getLogger("fresh_storage")


def filename(value):
    value = unicodedata.normalize("NFC", value).strip()
    if (
        not value
        or len(value) > 255
        or value in {".", ".."}
        or any(ord(c) < 32 or c in "/\\" for c in value)
    ):
        raise HTTPException(422, "Недопустимое имя файла")
    return value


class Files:
    def __init__(self, db, settings):
        self.db, self.settings = db, settings
        self.root = settings.directory.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        for name in ("users", "staging", ".server"):
            path = self.root / name
            path.mkdir(exist_ok=True)
            self.safe(path)
        self.pool = VolumePool(self.root, settings.storage_directories, db)
        key = self.root / ".server" / "share.key"
        if not key.exists():
            with db.connect() as connection:
                if connection.execute("SELECT 1 FROM shares LIMIT 1").fetchone():
                    raise RuntimeError("Missing share key; restore it from backup")
            with key.open("xb") as f:
                f.write(os.urandom(32))
        self.safe(key)
        self.key = key.read_bytes()
        if len(self.key) != 32:
            raise RuntimeError("Invalid share key; restore it from backup")
        self.locks = WeakValueDictionary()
        self.slots = asyncio.Semaphore(8)

    def recover(self):
        # A power loss between rename and SQLite commit must not strand an upload.
        with self.db.connect() as connection:
            pending = connection.execute(
                "SELECT id,owner,volume FROM uploads WHERE state='uploading'"
            ).fetchall()
        for item in pending:
            stage, target = (
                self.stage(item["id"], item["volume"]),
                self.blob(item["owner"], item["id"], item["volume"]),
            )
            if not stage.exists() and target.exists():
                os.replace(target, stage)
        self.maintain()

    def safe(self, path, root=None):
        root = root or self.root
        if not path.resolve().is_relative_to(root):
            raise RuntimeError("Storage path escaped its directory")
        for part in [path, *path.parents]:
            if part == root:
                break
            if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
                raise RuntimeError("Links inside storage are not supported")
        return path

    def blob(self, owner, ident, volume=None):
        if not re.fullmatch("[a-f0-9]{32}", owner) or not re.fullmatch("[a-f0-9]{32}", ident):
            raise HTTPException(404, "Файл не найден")
        root = self.pool.location("entries", ident, volume)
        directory = root / "users" / owner
        self.safe(directory, root)
        directory.mkdir(exist_ok=True)
        return self.safe(directory / ident, root)

    def stage(self, ident, volume=None):
        if not re.fullmatch("[a-f0-9]{32}", ident):
            raise HTTPException(404, "Загрузка не найдена")
        root = self.pool.location("uploads", ident, volume)
        return self.safe(root / "staging" / ident, root)

    def entry(self, owner, ident, db=None):
        if db is None:
            with self.db.connect() as connection:
                return self.entry(owner, ident, connection)
        row = db.execute("SELECT * FROM entries WHERE id=? AND owner=?", (ident, owner)).fetchone()
        if not row:
            raise HTTPException(404, "Файл или папка не найдены")
        return dict(row)

    def parent(self, owner, ident, db):
        if ident and self.entry(owner, ident, db)["kind"] != "folder":
            raise HTTPException(400, "Выберите папку")

    def available(self, db, owner, parent, name):
        if db.execute(
            "SELECT 1 FROM uploads WHERE owner=? AND parent IS ? AND name=? COLLATE NOCASE AND state='uploading'",
            (owner, parent, name),
        ).fetchone():
            raise HTTPException(409, "Имя занято незавершённой загрузкой")

    def listing(self, owner, parent):
        with self.db.connect() as db:
            self.parent(owner, parent, db)
            rows = db.execute(
                "SELECT * FROM entries WHERE owner=? AND parent IS ? ORDER BY kind DESC,name COLLATE NOCASE",
                (owner, parent),
            ).fetchall()
            crumbs, node = [], parent
            while node:
                item = self.entry(owner, node, db)
                crumbs.insert(0, {"id": node, "name": item["name"]})
                node = item["parent"]
        return {"entries": [dict(r) for r in rows], "breadcrumbs": crumbs}

    @contextmanager
    def changes(self):
        try:
            with self.db.transaction() as db:
                yield db
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Такое имя уже занято. Выберите другое") from None

    def folder(self, owner, name, parent):
        ident, name = uuid.uuid4().hex, filename(name)
        with self.changes() as db:
            self.parent(owner, parent, db)
            self.available(db, owner, parent, name)
            db.execute(
                "INSERT INTO entries(id,owner,parent,name,kind,created,modified) VALUES(?,?,?,?,'folder',?,?)",
                (ident, owner, parent, name, now(), now()),
            )
        return self.entry(owner, ident)

    def rename(self, owner, ident, name):
        name = filename(name)
        with self.changes() as db:
            item = self.entry(owner, ident, db)
            self.available(db, owner, item["parent"], name)
            db.execute("UPDATE entries SET name=?,modified=? WHERE id=?", (name, now(), ident))
        return self.entry(owner, ident)

    def delete(self, owner, ident):
        with self.db.transaction() as db:
            self.entry(owner, ident, db)
            rows = db.execute(
                "WITH RECURSIVE tree(id) AS (SELECT ? UNION ALL SELECT e.id FROM entries e JOIN tree t ON e.parent=t.id WHERE e.owner=?) SELECT e.id,e.volume FROM entries e JOIN tree t ON e.id=t.id WHERE e.kind='file'",
                (ident, owner),
            ).fetchall()
            pending = db.execute(
                "WITH RECURSIVE tree(id) AS (SELECT ? UNION ALL SELECT e.id FROM entries e JOIN tree t ON e.parent=t.id WHERE e.owner=?) SELECT u.id,u.volume FROM uploads u JOIN tree t ON u.parent=t.id WHERE u.owner=?",
                (ident, owner, owner),
            ).fetchall()
            db.executemany(
                "INSERT INTO garbage(kind,owner,target,volume) VALUES('blob',?,?,?)",
                [(owner, row["id"], row["volume"]) for row in rows],
            )
            db.executemany(
                "INSERT INTO garbage(kind,owner,target,volume) VALUES('stage',?,?,?)",
                [(owner, row["id"], row["volume"]) for row in pending],
            )
            db.execute("DELETE FROM entries WHERE id=? AND owner=?", (ident, owner))
        self.sweep()
        LOG.info("Объект хранилища удалён; занятые файлы будут очищены после освобождения.")
        return {"message": "Удалено"}

    def sweep(self):
        # A durable deletion queue survives open Windows handles and server crashes.
        with self.db.connect() as db:
            rows = db.execute("SELECT * FROM garbage ORDER BY id LIMIT 100").fetchall()
        for row in rows:
            try:
                path = (
                    self.stage(row["target"], row["volume"])
                    if row["kind"] == "stage"
                    else self.blob(row["owner"], row["target"], row["volume"])
                )
                path.unlink(missing_ok=True)
            except (OSError, VolumeError):
                continue
            with self.db.transaction() as db:
                db.execute("DELETE FROM garbage WHERE id=?", (row["id"],))

    def maintain(self):
        with self.db.transaction() as db:
            expired = db.execute(
                "SELECT id,owner,volume FROM uploads WHERE state='uploading' AND expires<=?",
                (now(),),
            ).fetchall()
            db.executemany(
                "INSERT INTO garbage(kind,owner,target,volume) VALUES('stage',?,?,?)",
                [(row["owner"], row["id"], row["volume"]) for row in expired],
            )
            db.execute("DELETE FROM uploads WHERE expires<=?", (now(),))
            db.execute("DELETE FROM sessions WHERE expires<=?", (now(),))
            db.execute("DELETE FROM actions WHERE expires<=?", (now(),))
        self.sweep()

    def upload(self, owner, name, parent, size, sha256):
        ident, name = uuid.uuid4().hex, filename(name)
        self.maintain()
        with self.db.transaction() as db:
            self.parent(owner, parent, db)
            if (
                db.execute(
                    "SELECT 1 FROM entries WHERE owner=? AND parent IS ? AND name=? COLLATE NOCASE",
                    (owner, parent, name),
                ).fetchone()
                or db.execute(
                    "SELECT 1 FROM uploads WHERE owner=? AND parent IS ? AND name=? COLLATE NOCASE AND state IN ('uploading','verifying')",
                    (owner, parent, name),
                ).fetchone()
            ):
                raise HTTPException(409, "Имя уже занято файлом или незавершённой загрузкой")
            active = db.execute(
                "SELECT count(*) FROM uploads WHERE owner=? AND state IN ('uploading','verifying')",
                (owner,),
            ).fetchone()[0]
            if active >= 10:
                raise HTTPException(429, "Завершите или отмените предыдущие загрузки")
            volume = self.pool.choose(db, size, self.settings.minimum_free_bytes)
            used = db.execute(
                "SELECT coalesce(sum(size),0) FROM entries WHERE owner=?", (owner,)
            ).fetchone()[0]
            pending = db.execute(
                "SELECT coalesce(sum(size),0) FROM uploads WHERE owner=? AND state IN ('uploading','verifying')",
                (owner,),
            ).fetchone()[0]
            if (
                self.settings.quota_bytes is not None
                and used + pending + size > self.settings.quota_bytes
            ):
                raise HTTPException(507, "Недостаточно места в вашем хранилище")
            self.stage(ident, volume).touch(exist_ok=False)
            db.execute(
                "INSERT INTO uploads(id,owner,parent,name,size,sha256,expires,created,volume) VALUES(?,?,?,?,?,?,?,?,?)",
                (ident, owner, parent, name, size, sha256, now() + 7 * 86400, now(), volume),
            )
        LOG.info("Создана загрузка: %d байт.", size)
        return self.status(owner, ident)

    def status(self, owner, ident):
        with self.db.connect() as db:
            row = db.execute(
                "SELECT * FROM uploads WHERE id=? AND owner=?", (ident, owner)
            ).fetchone()
        if not row:
            raise HTTPException(404, "Загрузка не найдена")
        return dict(row)

    async def append(self, owner, ident, offset, request):
        async with self.slots, self.locks.setdefault(ident, asyncio.Lock()):
            item = self.status(owner, ident)
            if item["state"] != "uploading" or item["received"] != offset:
                raise HTTPException(409, "Проверьте смещение загрузки")
            path, written = self.stage(ident), 0
            with path.open("r+b") as f:
                if f.seek(0, 2) < offset:
                    raise HTTPException(
                        409, "Данные загрузки повреждены. Отмените и начните заново"
                    )
                f.truncate(offset)
                f.seek(offset)
                try:
                    async for block in request.stream():
                        written += len(block)
                        if (
                            written > self.settings.max_chunk_bytes
                            or offset + written > item["size"]
                        ):
                            raise HTTPException(413, "Превышен размер части загрузки")
                        f.write(block)
                    f.flush()
                    os.fsync(f.fileno())
                    with self.db.transaction() as db:
                        changed = db.execute(
                            "UPDATE uploads SET received=?,expires=? WHERE id=? AND state='uploading' AND received=?",
                            (offset + written, now() + 7 * 86400, ident, offset),
                        ).rowcount
                        if not changed:
                            raise HTTPException(409, "Загрузка отменена")
                except BaseException:
                    # A storage/driver error can arrive after a successful commit.
                    # Never truncate bytes that SQLite already acknowledged.
                    try:
                        with self.db.connect() as db:
                            saved = db.execute(
                                "SELECT received FROM uploads WHERE id=?", (ident,)
                            ).fetchone()
                        f.truncate(saved["received"] if saved else offset)
                    except sqlite3.Error:
                        # Keep a possibly uncommitted tail; the next append reconciles it.
                        pass
                    raise
            return self.status(owner, ident)

    async def complete(self, owner, ident):
        async with self.slots, self.locks.setdefault(ident, asyncio.Lock()):
            item = self.status(owner, ident)
            if item["state"] == "complete":
                return item
            if item["state"] != "uploading" or item["received"] != item["size"]:
                raise HTTPException(409, "Сначала загрузите все части файла")
            path = self.stage(ident)
            cancelled = threading.Event()

            def checksum():
                with path.open("rb") as f:
                    result = hashlib.sha256()
                    while block := f.read(1024 * 1024):
                        if cancelled.is_set():
                            return None
                        result.update(block)
                    return result.hexdigest()

            try:
                checksum_value = await asyncio.to_thread(checksum)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            if checksum_value != item["sha256"]:
                LOG.warning("SHA-256 не совпал. Файл не опубликован.")
                raise HTTPException(
                    422, "Контрольная сумма не совпала. Отмените загрузку и повторите"
                )
            entry = ident
            target = self.blob(owner, entry)
            moved = False
            try:
                with self.changes() as db:
                    self.parent(owner, item["parent"], db)
                    if not db.execute(
                        "SELECT 1 FROM uploads WHERE id=? AND state='uploading'", (ident,)
                    ).fetchone():
                        raise HTTPException(409, "Загрузка отменена")
                    os.replace(path, target)
                    moved = True
                    db.execute(
                        "INSERT INTO entries(id,owner,parent,name,kind,size,sha256,created,modified,volume) VALUES(?,?,?,?,'file',?,?,?,?,?)",
                        (
                            entry,
                            owner,
                            item["parent"],
                            item["name"],
                            item["size"],
                            item["sha256"],
                            now(),
                            now(),
                            item["volume"],
                        ),
                    )
                    db.execute(
                        "UPDATE uploads SET state='complete',entry=? WHERE id=?", (entry, ident)
                    )
            except BaseException:
                if moved:
                    # Check actual state: a commit may have succeeded before its acknowledgement failed.
                    with self.db.connect() as db:
                        committed = db.execute(
                            "SELECT 1 FROM entries WHERE id=? AND owner=?", (entry, owner)
                        ).fetchone()
                    if not committed and target.exists():
                        os.replace(target, path)
                raise
            LOG.info("Загрузка завершена, целостность проверена: %d байт.", item["size"])
            return self.status(owner, ident)

    async def cancel(self, owner, ident):
        async with self.locks.setdefault(ident, asyncio.Lock()):
            item = self.status(owner, ident)
            with self.db.transaction() as db:
                db.execute(
                    "INSERT INTO garbage(kind,owner,target,volume) VALUES('stage',?,?,?)",
                    (owner, ident, item["volume"]),
                )
                db.execute("DELETE FROM uploads WHERE id=? AND owner=?", (ident, owner))
            self.sweep()
        LOG.info("Незавершённая загрузка отменена.")
        return {"message": "Загрузка отменена"}

    def token(self, ident):
        signature = (
            base64.urlsafe_b64encode(hmac.digest(self.key, ident.encode(), "sha256"))
            .decode()
            .rstrip("=")
        )
        return ident + "." + signature

    def share(self, owner, entry, hours):
        with self.db.transaction() as db:
            item = self.entry(owner, entry, db)
            if item["kind"] != "file":
                raise HTTPException(422, "Ссылку можно создать для файла")
            ident = uuid.uuid4().hex
            db.execute(
                "INSERT INTO shares VALUES(?,?,?,?,0,?)",
                (ident, entry, owner, now() + hours * 3600, now()),
            )
        return {"url": self.settings.origin + "/s/" + self.token(ident), "id": ident}

    def shared(self, token):
        if not re.fullmatch(r"[a-f0-9]{32}\.[A-Za-z0-9_-]{43}", token) or not hmac.compare_digest(
            token, self.token(token[:32])
        ):
            raise HTTPException(404, "Ссылка недоступна")
        with self.db.connect() as db:
            row = db.execute(
                "SELECT e.*,s.expires FROM shares s JOIN entries e ON e.id=s.entry AND e.owner=s.owner WHERE s.id=? AND s.revoked=0 AND s.expires>?",
                (token[:32], now()),
            ).fetchone()
        if not row:
            raise HTTPException(404, "Ссылка истекла или отключена")
        return dict(row)
