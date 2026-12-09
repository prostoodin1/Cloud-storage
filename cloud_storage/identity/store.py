from __future__ import annotations

import hashlib
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from argon2 import PasswordHasher

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS accounts(
 id TEXT PRIMARY KEY,email TEXT NOT NULL UNIQUE COLLATE NOCASE,name TEXT NOT NULL,
 password TEXT NOT NULL,verified INTEGER NOT NULL DEFAULT 0,version INTEGER NOT NULL DEFAULT 0,
 totp TEXT, pending_totp TEXT,last_totp INTEGER NOT NULL DEFAULT -1);
CREATE TABLE IF NOT EXISTS sessions(
 hash TEXT PRIMARY KEY,account TEXT NOT NULL,device TEXT NOT NULL,expires INTEGER NOT NULL,
 absolute_expires INTEGER NOT NULL,version INTEGER NOT NULL,kind TEXT NOT NULL,csrf TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS actions(
 hash TEXT PRIMARY KEY,account TEXT NOT NULL,purpose TEXT NOT NULL,expires INTEGER NOT NULL,
 payload TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS codes(
 hash TEXT PRIMARY KEY,account TEXT NOT NULL,client TEXT NOT NULL,redirect TEXT NOT NULL,
 challenge TEXT NOT NULL,expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS servers(
 id TEXT PRIMARY KEY,owner TEXT NOT NULL,name TEXT NOT NULL,url TEXT NOT NULL,
 secret TEXT NOT NULL,last_seen INTEGER NOT NULL DEFAULT 0,ready INTEGER NOT NULL DEFAULT 0,
 enabled INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS members(
 server TEXT NOT NULL,account TEXT NOT NULL,quota INTEGER NOT NULL,permission TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1,version INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(server,account));
CREATE TABLE IF NOT EXISTS migrations(
 server TEXT NOT NULL,account TEXT NOT NULL,local_user TEXT NOT NULL,
 PRIMARY KEY(server,account),UNIQUE(server,local_user));
CREATE TABLE IF NOT EXISTS invitations(
 hash TEXT PRIMARY KEY,server TEXT NOT NULL,email TEXT NOT NULL,quota INTEGER NOT NULL,
 permission TEXT NOT NULL,expires INTEGER NOT NULL,consumed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS recovery(account TEXT NOT NULL,hash TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS attempts(key TEXT PRIMARY KEY,start INTEGER NOT NULL,count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,at INTEGER NOT NULL,account TEXT,action TEXT NOT NULL,target TEXT);
"""


def now():
    return int(time.time())


def digest(value: str):
    return hashlib.sha256(value.encode()).hexdigest()


def token():
    return secrets.token_urlsafe(32)


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1)
        with self.db() as db:
            db.executescript(SCHEMA)
        self.dummy_hash = self.hasher.hash(token())

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def audit(self, db, account, action, target=""):
        db.execute(
            "INSERT INTO audit(at,account,action,target) VALUES(?,?,?,?)",
            (now(), account, action, target),
        )

    def limit(self, key, count=10, seconds=300):
        with self.db() as db:
            db.execute("DELETE FROM attempts WHERE start<?", (now() - 86400,))
            db.execute(
                "INSERT INTO attempts VALUES(?,?,1) ON CONFLICT(key) DO UPDATE SET start=CASE WHEN start<=? THEN ? ELSE start END,count=CASE WHEN start<=? THEN 1 ELSE count+1 END",
                (key, now(), now()-seconds, now(), now()-seconds),
            )
            return (
                db.execute("SELECT count FROM attempts WHERE key=?", (key,)).fetchone()[0] <= count
            )

    def action(self, db, account, purpose, payload="", ttl=900):
        value = token()
        db.execute("DELETE FROM actions WHERE expires<?", (now(),))
        db.execute("DELETE FROM actions WHERE account=? AND purpose=?", (account, purpose))
        db.execute(
            "INSERT INTO actions VALUES(?,?,?,?,?)",
            (digest(value), account, purpose, now() + ttl, payload),
        )
        return value

    def session(self, db, account, device, kind="browser", absolute=None):
        db.execute("DELETE FROM sessions WHERE expires<=? OR absolute_expires<=?", (now(), now()))
        value = ("cir_" if kind == "refresh" else "") + token()
        if kind == "browser":
            device += " · " + token()[:8]
        version = db.execute("SELECT version FROM accounts WHERE id=?", (account,)).fetchone()[0]
        absolute = absolute or now() + 30 * 86400
        db.execute(
            "INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?)",
            (
                digest(value),
                account,
                device,
                min(now() + (900 if kind == "access" else 30 * 86400), absolute),
                absolute,
                version,
                kind,
                token(),
            ),
        )
        return value

    def backup(self, destination: Path):
        """Consistent SQLite backup, including committed WAL pages."""
        if destination.resolve() == self.path.resolve():
            raise ValueError("Backup destination must differ from the live database")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as source, sqlite3.connect(destination) as target:
            source.backup(target)
            if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Backup integrity check failed")
