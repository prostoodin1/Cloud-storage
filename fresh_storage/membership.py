"""Automatic per-install enrollment over CA-pinned SSH, never a shared private key."""

import asyncio
import hashlib
import json
import sqlite3
import time
from pathlib import Path

import asyncssh

from .control import atomic_json
from .mesh import SUFFIX, Endpoint, MeshNode, private_file


def identity_id(key):
    return hashlib.sha256(key.export_public_key()).hexdigest()[:32]


class EnrollmentAuthority:
    """Operator-only signer. Anonymous network membership grants no file access.

    SQLite caps new identities per source/day and globally, including restarts.
    The SSH handshake proves key ownership before this method is reached.
    """

    def __init__(self, folder, per_ip=100, maximum=10000):
        self.folder = Path(folder)
        self.key = asyncssh.read_private_key(self.folder / "authority.key")
        self.per_ip, self.maximum = per_ip, maximum
        self.path = self.folder / "enrollment.sqlite3"
        with sqlite3.connect(self.path) as con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS members(id TEXT PRIMARY KEY, key TEXT NOT NULL, ip TEXT NOT NULL, day INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)"
            )

    def issue(self, key, ip):
        if not key or key.get_algorithm() != "ssh-ed25519":
            raise ValueError("Ed25519 identity required")
        ident, public = identity_id(key), key.export_public_key().decode()
        with sqlite3.connect(self.path) as con:
            con.execute("BEGIN IMMEDIATE")
            old = con.execute("SELECT key,revoked FROM members WHERE id=?", (ident,)).fetchone()
            if old and (old[0] != public or old[1]):
                raise ValueError("Identity revoked or mismatched")
            if not old:
                count = con.execute("SELECT count(*) FROM members").fetchone()[0]
                day = int(time.time() // 86400)
                recent = con.execute(
                    "SELECT count(*) FROM members WHERE ip=? AND day=?", (ip, day)
                ).fetchone()[0]
                if count >= self.maximum or recent >= self.per_ip:
                    raise ValueError("Enrollment capacity reached")
                con.execute(
                    "INSERT INTO members(id,key,ip,day) VALUES(?,?,?,?)", (ident, public, ip, day)
                )
        return {
            "id": ident,
            "user": self.key.generate_user_certificate(
                key,
                ident,
                principals=[ident],
                valid_after="-5m",
                valid_before="+7d",
                permit_agent_forwarding=False,
                permit_x11_forwarding=False,
                permit_pty=False,
                permit_user_rc=False,
            )
            .export_certificate()
            .decode(),
            "host": self.key.generate_host_certificate(
                key,
                ident,
                principals=[ident + SUFFIX],
                valid_after="-5m",
                valid_before="+7d",
            )
            .export_certificate()
            .decode(),
            "expires": time.time() + 7 * 86400,
        }


def prepare_identity(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "identity.key"
    if not path.exists():
        private_file(path, asyncssh.generate_private_key("ssh-ed25519").export_private_key())
    return asyncssh.read_private_key(path)


class AutomaticMesh:
    def __init__(self, folder, descriptor=None, backend_port=None, **options):
        self.folder = Path(folder)
        self.descriptor = (
            Path(descriptor) if descriptor else Path(__file__).with_name("mesh-network.json")
        )
        self.backend_port, self.options = backend_port, options
        self.key = prepare_identity(self.folder)
        self.id = identity_id(self.key)
        self.node, self.task = None, None
        self.phase, self.error, self.closing = "waiting", None, False
        self.config = self.folder / "network.json"

    @property
    def links(self):
        return self.node.links if self.node else {}

    async def open_owner(self, *args, **kwargs):
        if not self.node:
            raise ConnectionError("Network enrollment pending")
        return await self.node.open_owner(*args, **kwargs)

    def read_descriptor(self):
        value = json.loads(self.descriptor.read_text(encoding="utf-8"))
        if value.get("format") != 1:
            raise ValueError("Unsupported network directory")
        if not value.get("authority") or not value.get("seeds"):
            return None
        ca = asyncssh.import_public_key(value["authority"])
        seeds = [Endpoint.parse(item) for item in value["seeds"]]
        if len(seeds) > 8:
            raise ValueError("Too many network entry points")
        return value, ca, seeds

    async def enroll(self, ca, seeds):
        known = asyncssh.import_known_hosts(
            "@cert-authority *" + SUFFIX + " " + ca.export_public_key().decode()
        )
        for seed in seeds:
            try:
                async with asyncssh.connect(
                    seed.host,
                    seed.port,
                    username="enroll-" + self.id,
                    client_keys=[self.key],
                    known_hosts=known,
                    host_key_alias=seed.id + SUFFIX,
                    agent_path=None,
                    config=None,
                    password_auth=False,
                    kbdint_auth=False,
                    connect_timeout=5,
                    login_timeout=10,
                ) as connection:
                    result = await connection.run("mesh-enroll", check=True, timeout=10)
                    if len(result.stdout) > 16384:
                        raise ValueError("Oversized enrollment response")
                    value = json.loads(result.stdout)
                    if value["id"] != self.id:
                        raise ValueError("Enrollment identity mismatch")
                    for kind in ("user", "host"):
                        cert = asyncssh.import_certificate(value[kind])
                        if cert.signing_key != ca or cert.key != self.key.convert_to_public():
                            raise ValueError("Enrollment certificate mismatch")
                    # Durable commit marker is written after both certs. Retry after a crash.
                    (self.folder / "identity.user").write_text(value["user"], encoding="utf-8")
                    (self.folder / "identity.host").write_text(value["host"], encoding="utf-8")
                    atomic_json(self.folder / "certificate.json", value)
                    return value
            except (OSError, asyncssh.Error, ValueError, KeyError, TimeoutError):
                continue
        raise ConnectionError("No trusted enrollment endpoint available")

    async def run(self):
        delay = 1
        while not self.closing:
            try:
                descriptor = self.read_descriptor()
                if not descriptor:
                    self.phase = "unconfigured"
                    await asyncio.sleep(10)
                    continue
                value, ca, seeds = descriptor
                self.phase = "enrolling"
                # Re-enroll with the SAME local key on every launch; idempotent and revocable.
                certs = await self.enroll(ca, seeds)
                (self.folder / "authority.pub").write_bytes(ca.export_public_key())
                policy = json.loads(self.config.read_text()) if self.config.exists() else {}
                config = dict(
                    format=1,
                    id=self.id,
                    listen_host="127.0.0.1",
                    listen_port=0,
                    help_network=True,
                    relay_bytes_per_second=2 * 1024**2,
                    relay_daily_bytes=1024**3,
                    max_transfers=8,
                )
                config.update({k: policy[k] for k in config if k in policy})
                config.update(self.options)
                config.update(
                    format=1,
                    id=self.id,
                    seeds=[vars(s) for s in seeds],
                    virtual_helpers=True,
                    allow_private_peers=value.get("allow_private_peers", False),
                )
                atomic_json(self.config, config)
                self.node = MeshNode(self.config, self.backend_port)
                await self.node.start()
                self.phase, self.error, delay = "ready", None, 1
                # Renew ahead of expiry; new incoming paths reconnect through normal retry.
                await asyncio.sleep(max(60, certs["expires"] - time.time() - 86400))
            except (OSError, ValueError, KeyError, TypeError, ConnectionError, asyncssh.Error):
                self.phase, self.error = (
                    "waiting",
                    "Не удаётся подключиться к доверенным узлам сети; повторяю автоматически",
                )
            finally:
                if self.node:
                    await self.node.close()
                    self.node = None
            if not self.closing:
                await asyncio.sleep(delay)
                delay = min(30, delay * 2)

    async def start(self):
        self.task = asyncio.create_task(self.run())
        return self

    def snapshot(self):
        result = (
            self.node.snapshot()
            if self.node
            else {
                "id": self.id,
                "status": self.phase,
                "relays": [],
                "served_nodes": [],
                "help_network": True,
                "relay_bytes_today": 0,
                "relay_daily_limit": 1024**3,
                "relay_bytes_per_second": 2 * 1024**2,
                "active_transfers": 0,
            }
        )
        result.update(enrollment=self.phase, network_error=self.error)
        if self.phase == "unconfigured":
            result["detail"] = (
                "Публичные начальные узлы общей сети ещё не опубликованы. Локальные файлы доступны."
            )
        return result

    async def close(self):
        self.closing = True
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
