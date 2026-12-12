import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users(
 id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
 password TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0,
 enabled INTEGER NOT NULL DEFAULT 1, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
 hash TEXT PRIMARY KEY, user TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 csrf TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS actions(
 hash TEXT PRIMARY KEY, user TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 purpose TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS entries(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(id),
 parent TEXT REFERENCES entries(id) ON DELETE CASCADE, name TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('file','folder')), size INTEGER NOT NULL DEFAULT 0,
 mime TEXT NOT NULL DEFAULT 'application/octet-stream', sha256 TEXT,
 created INTEGER NOT NULL, modified INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS unique_entry_name
 ON entries(owner,ifnull(parent,''),name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS entries_by_owner ON entries(owner,parent);
CREATE TABLE IF NOT EXISTS uploads(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(id),
 parent TEXT REFERENCES entries(id) ON DELETE CASCADE,
 name TEXT NOT NULL, size INTEGER NOT NULL, received INTEGER NOT NULL DEFAULT 0,
 sha256 TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'uploading',
 entry TEXT REFERENCES entries(id) ON DELETE SET NULL, error TEXT NOT NULL DEFAULT '',
 expires INTEGER NOT NULL, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS shares(
 id TEXT PRIMARY KEY, entry TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
 owner TEXT NOT NULL REFERENCES users(id), expires INTEGER NOT NULL,
 revoked INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS limits(key TEXT PRIMARY KEY, start INTEGER NOT NULL, count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS garbage(
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('blob','stage')),
 owner TEXT NOT NULL, target TEXT NOT NULL);
"""


def now():
    return int(time.time())


def opaque():
    return secrets.token_urlsafe(32)


class Database:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(SCHEMA)
        # Additive migration: the original directory remains volume 'legacy'.
        with self.transaction() as db:
            if "approved" not in {row["name"] for row in db.execute("PRAGMA table_info(users)")}:
                db.execute("ALTER TABLE users ADD COLUMN approved INTEGER NOT NULL DEFAULT 1")
            for table in ("entries", "uploads", "garbage"):
                if "volume" not in {
                    row["name"] for row in db.execute("PRAGMA table_info(" + table + ")")
                }:
                    db.execute(
                        "ALTER TABLE " + table + " ADD COLUMN volume TEXT NOT NULL DEFAULT 'legacy'"
                    )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA busy_timeout=15000")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def limit(self, key: str, maximum: int, seconds: int):
        at = now()
        with self.transaction() as db:
            db.execute("DELETE FROM limits WHERE start<?", (at - 86400,))
            row = db.execute("SELECT start,count FROM limits WHERE key=?", (key,)).fetchone()
            count = row["count"] + 1 if row and row["start"] > at - seconds else 1
            start = row["start"] if row and row["start"] > at - seconds else at
            db.execute(
                "INSERT INTO limits VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET start=excluded.start,count=excluded.count",
                (key, start, count),
            )
        return count <= maximum
