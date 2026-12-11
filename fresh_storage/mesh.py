"""Experimental member network: authenticated SSH routing, SSH inside SSH for E2E.

No relay gets an HTTP connection or a storage path. It carries an opaque inner
SSH session authenticated to the owner, which exposes only Cloud Storage HTTP.
"""

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import asyncssh

from .control import atomic_json

LOG = logging.getLogger("fresh_storage")
NODE = re.compile(r"[a-f0-9]{32}")
SUFFIX = ".cloud-storage.mesh"


def private_file(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(data)


def create_authority(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    key = asyncssh.generate_private_key("ssh-ed25519")
    private_file(folder / "authority.key", key.export_private_key())
    private_file(folder / "authority.pub", key.export_public_key())


def issue_member(authority, folder, ident=None):
    """Offline enrollment; the authority private key never goes into installers."""
    folder, authority = Path(folder), Path(authority)
    ident = ident or uuid.uuid4().hex
    if not NODE.fullmatch(ident):
        raise ValueError("Invalid node ID")
    folder.mkdir(parents=True, exist_ok=True)
    ca = asyncssh.read_private_key(authority / "authority.key")
    key = asyncssh.generate_private_key("ssh-ed25519")
    private_file(folder / "identity.key", key.export_private_key())
    private_file(
        folder / "identity.user",
        ca.generate_user_certificate(
            key,
            ident,
            principals=[ident],
            valid_after="-5m",
            valid_before="+365d",
            permit_agent_forwarding=False,
            permit_x11_forwarding=False,
            permit_pty=False,
            permit_user_rc=False,
        ).export_certificate(),
    )
    private_file(
        folder / "identity.host",
        ca.generate_host_certificate(
            key,
            ident,
            principals=[ident + SUFFIX],
            valid_after="-5m",
            valid_before="+365d",
        ).export_certificate(),
    )
    private_file(folder / "authority.pub", ca.export_public_key())
    atomic_json(
        folder / "network.json",
        {
            "format": 1,
            "id": ident,
            "listen_host": "127.0.0.1",
            "listen_port": 0,
            "seeds": [],
            "help_network": True,
            "relay_bytes_per_second": 2 * 1024**2,
            "relay_daily_bytes": 1024**3,
            "max_transfers": 8,
        },
    )
    return ident


@dataclass(frozen=True)
class Endpoint:
    id: str
    host: str
    port: int

    @classmethod
    def parse(cls, value):
        result = cls(value["id"], value["host"], value["port"])
        if (
            not NODE.fullmatch(result.id)
            or not isinstance(result.host, str)
            or not result.host
            or len(result.host) > 253
        ):
            raise ValueError("Invalid mesh endpoint")
        if type(result.port) is not int or not 1 <= result.port <= 65535:
            raise ValueError("Invalid mesh port")
        return result


class RelayBudget:
    def __init__(self, path, rate, daily):
        if type(rate) is not int or rate < 1 or type(daily) is not int or daily < 0:
            raise ValueError("Invalid relay limits")
        self.path, self.rate, self.daily = path, rate, daily
        self.day, self.used, self.total = int(time.time() // 86400), 0, 0
        self.next_at, self.saved = 0.0, 0.0
        if path.exists():
            value = json.loads(path.read_text(encoding="utf-8"))
            self.total = int(value["total"])
            if value["day"] == self.day:
                self.used = int(value["used"])

    def available(self):
        day = int(time.time() // 86400)
        if day != self.day:
            self.day, self.used = day, 0
        return self.used < self.daily

    async def consume(self, size):
        self.available()
        if self.used + size > self.daily:
            raise ConnectionError("Relay daily budget exhausted")
        self.used += size
        self.total += size
        now = time.monotonic()
        delay = max(0, self.next_at - now)
        self.next_at = max(now, self.next_at) + size / self.rate
        if delay:
            await asyncio.sleep(delay)
        if now - self.saved >= 1:
            self.save()
            self.saved = now

    def save(self):
        atomic_json(self.path, {"day": self.day, "used": self.used, "total": self.total})


class VirtualListener(asyncssh.SSHListener):
    """A named reverse channel, not a TCP listener or an arbitrary public port."""

    def __init__(self, node, owner, connection):
        super().__init__()
        self.node, self.owner, self.connection = node, owner, connection
        node.owners[owner] = connection

    def get_port(self):
        return 443

    def close(self):
        if self.node.owners.get(self.owner) is self.connection:
            self.node.owners.pop(self.owner, None)


class MemberServer(asyncssh.SSHServer):
    def __init__(self, node):
        self.node = node
        self.connection = None
        self.listener = None
        self.enrolling = False

    def connection_made(self, connection):
        self.connection = connection
        if len(self.node.incoming) >= 128:
            connection.close()
            return
        self.node.incoming.add(connection)

    def connection_lost(self, exc):
        if self.listener:
            self.listener.close()
        self.node.incoming.discard(self.connection)
        for ident, (connection, _) in list(self.node.advertised.items()):
            if connection is self.connection:
                self.node.advertised.pop(ident, None)
        for ident, connection in list(self.node.helpers.items()):
            if connection is self.connection:
                self.node.helpers.pop(ident, None)

    def begin_auth(self, username):
        return True

    def public_key_auth_supported(self):
        return True

    def validate_ca_key(self, username, key):
        return (
            bool(NODE.fullmatch(username))
            and username not in self.node.revoked
            and key == self.node.ca
        )

    def validate_public_key(self, username, key):
        # SSH proves possession of this key before allowing the enrollment command.
        from .membership import identity_id

        self.enrolling = bool(
            self.node.enrollment
            and username == "enroll-" + identity_id(key)
            and key.get_algorithm() == "ssh-ed25519"
        )
        if self.enrolling:
            self.connection.set_extra_info(enrollment_key=key)
        return self.enrolling

    def server_requested(self, listen_host, listen_port):
        owner = self.connection.get_extra_info("username")
        if (
            self.enrolling
            or not self.node.help_network
            or self.listener
            or listen_host != owner + SUFFIX
            or listen_port != 443
        ):
            return False
        if owner in self.node.owners or len(self.node.owners) >= 128:
            return False
        self.listener = VirtualListener(self.node, owner, self.connection)
        return self.listener

    def connection_requested(self, host, port, orig_host, orig_port):
        if self.enrolling:
            return False
        if host == "cloud-storage" and port == 80 and self.node.backend_port:
            return self.connection.forward_connection("127.0.0.1", self.node.backend_port)
        target = host.removesuffix(SUFFIX)
        if host != target + SUFFIX or port != 443 or not NODE.fullmatch(target):
            return False
        owner = self.node.owners.get(target)
        gateway = None
        if not owner:
            # A private helper can carry opaque traffic back to an entry point.
            # Never recursively route through another virtual helper (no loops).
            candidates = [
                (ident, link)
                for ident, link in self.node.links.items()
                if ident not in self.node.virtual
                and target in self.node.relay_status.get(ident, {}).get("owners", [])
            ]
            candidates.sort(
                key=lambda item: (
                    self.node.relay_status.get(item[0], {}).get("active_transfers", 0),
                    hashlib.sha256((self.node.id + target + item[0]).encode()).digest(),
                )
            )
            gateway, owner = next(
                (item for item in candidates),
                (None, None),
            )
        if (
            not owner
            or not self.node.help_network
            or not self.node.budget.available()
            or self.node.active >= self.node.max_transfers
        ):
            return False

        async def route(reader, writer):
            if self.node.active >= self.node.max_transfers:
                writer.close()
                return
            self.node.active += 1
            self.node.forwarding[target] = {"gateway": gateway}
            remote_writer = None
            try:
                remote_reader, remote_writer = await asyncio.wait_for(
                    owner.open_connection(host, 443, "mesh", 0), 10
                )
                await self.node.bridge(reader, writer, remote_reader, remote_writer)
            except (OSError, asyncssh.Error, TimeoutError):
                pass
            finally:
                self.node.active -= 1
                writer.close()
                if remote_writer:
                    remote_writer.close()

        return route


class MeshNode:
    def __init__(self, config, backend_port=None, enrollment=None):
        self.config = Path(config).resolve()
        value = json.loads(self.config.read_text(encoding="utf-8"))
        self.folder, self.id = self.config.parent, value["id"]
        if value.get("format") != 1 or not NODE.fullmatch(self.id):
            raise ValueError("Invalid mesh configuration")
        self.backend_port = backend_port
        self.enrollment = enrollment
        self.host, self.port = value.get("listen_host", "127.0.0.1"), value.get("listen_port", 0)
        if type(self.port) is not int or not 0 <= self.port <= 65535:
            raise ValueError("Invalid mesh listener")
        self.seeds = [Endpoint.parse(item) for item in value.get("seeds", [])]
        if len(self.seeds) > 8:
            raise ValueError("At most 8 bootstrap relays")
        self.help_network = value.get("help_network", True)
        if type(self.help_network) is not bool:
            raise ValueError("Invalid help_network")
        self.max_transfers = value.get("max_transfers", 8)
        if type(self.max_transfers) is not int or not 1 <= self.max_transfers <= 64:
            raise ValueError("Invalid transfer limit")
        self.revoked = set(value.get("revoked", []))
        self.advertise = Endpoint.parse(value["advertise"]) if value.get("advertise") else None
        if self.advertise and self.advertise.id != self.id:
            raise ValueError("Advertised identity mismatch")
        if self.advertise and self.advertise.port != self.port:
            raise ValueError("A relay needs a fixed listener port matching its advertised endpoint")
        self.allow_private_peers = value.get("allow_private_peers", False)
        self.ca = asyncssh.read_public_key(self.folder / "authority.pub")
        self.key = asyncssh.read_private_key(self.folder / "identity.key")
        self.host_cert = asyncssh.read_certificate(self.folder / "identity.host")
        self.user_cert = asyncssh.read_certificate(self.folder / "identity.user")
        known = "@cert-authority *" + SUFFIX + " " + self.ca.export_public_key().decode()
        self.known_hosts = asyncssh.import_known_hosts(known)
        self.budget = RelayBudget(
            self.folder / "relay-usage.json",
            value.get("relay_bytes_per_second", 2 * 1024**2),
            value.get("relay_daily_bytes", 1024**3),
        )
        self.owners, self.links, self.incoming = {}, {}, set()
        self.helpers, self.virtual = {}, {}
        self.forwarding = {}
        self.virtual_enabled = value.get("virtual_helpers", False)
        self.relay_status = {}
        self.advertised, self.endpoints = {}, {endpoint.id: endpoint for endpoint in self.seeds}
        self.tasks, self.flows = set(), set()
        self.listener, self.closing, self.active = None, False, 0
        self.reconnects = 0

    def client_options(self):
        return dict(
            username=self.id,
            client_keys=[(self.key, self.user_cert)],
            known_hosts=self.known_hosts,
            agent_path=None,
            config=None,
            password_auth=False,
            kbdint_auth=False,
            keepalive_interval=5,
            keepalive_count_max=3,
            connect_timeout=5,
            login_timeout=10,
        )

    async def connect(self, endpoint, tunnel=None):
        via = self.virtual.get(endpoint.id)
        if via:
            tunnel = self.links.get(via)
            if not tunnel or tunnel.is_closed():
                raise ConnectionError("Helper gateway disconnected")
        return await asyncssh.connect(
            endpoint.host,
            endpoint.port,
            host_key_alias=endpoint.id + SUFFIX,
            tunnel=tunnel,
            **self.client_options(),
        )

    @staticmethod
    async def close_connection(connection):
        connection.close()
        try:
            await asyncio.wait_for(connection.wait_closed(), 2)
        except TimeoutError:
            connection.abort()

    async def start(self):
        self.listener = await asyncssh.create_server(
            lambda: MemberServer(self),
            self.host,
            self.port,
            server_host_keys=[(self.key, self.host_cert)],
            config=None,
            login_timeout=10,
            keepalive_interval=5,
            keepalive_count_max=3,
            password_auth=False,
            kbdint_auth=False,
            process_factory=self.process,
        )
        self.port = self.listener.get_port()
        for endpoint in self.seeds:
            if endpoint.id != self.id:
                self.tasks.add(asyncio.create_task(self.maintain(endpoint)))
        return self

    async def process(self, process):
        # A control-plane command only. Never invoke a shell or accept file paths.
        command = process.command or ""
        username = process.get_extra_info("username")
        if username.startswith("enroll-"):
            if command != "mesh-enroll" or not self.enrollment:
                process.exit(1)
                return
            try:
                key = process.channel.get_connection().get_extra_info("enrollment_key")
                peer = process.get_extra_info("peername")[0]
                value = self.enrollment.issue(key, peer)
                process.stdout.write(json.dumps(value) + "\n")
                process.exit(0)
            except (ValueError, OSError):
                process.exit(1)
            return
        if command == "mesh-help":
            connection = process.channel.get_connection()
            if self.owners.get(username) is connection:
                self.helpers[username] = connection
                process.exit(0)
            else:
                process.exit(1)
            return
        if command.startswith("mesh-announce ") and len(command) < 1024:
            try:
                endpoint = Endpoint.parse(json.loads(command[14:]))
                if endpoint.id != process.get_extra_info("username"):
                    raise ValueError("Identity mismatch")
                self.advertised[endpoint.id] = (process.channel.get_connection(), endpoint)
                process.exit(0)
            except (ValueError, KeyError, TypeError):
                process.exit(1)
            return
        if command != "mesh-status":
            process.exit(1)
            return
        peers = [vars(endpoint) for _, endpoint in self.advertised.values()]
        process.stdout.write(
            json.dumps(
                {
                    "id": self.id,
                    "owners": sorted(self.owners),
                    "peers": peers[:128],
                    "virtual_peers": sorted(self.helpers)[:128],
                    "help_network": self.help_network,
                    "budget_available": self.budget.available(),
                    "relay_bytes_today": self.budget.used,
                    "active_transfers": self.active,
                    "max_transfers": self.max_transfers,
                }
            )
            + "\n"
        )
        process.exit(0)

    async def discover(self, value):
        for item in value.get("peers", [])[:128]:
            if len(self.endpoints) >= 8:
                break
            endpoint = Endpoint.parse(item)
            if (
                endpoint.id == self.id
                or endpoint.id in self.endpoints
                or endpoint.id in self.revoked
            ):
                continue
            if not self.allow_private_peers:
                addresses = await asyncio.wait_for(
                    asyncio.get_running_loop().getaddrinfo(endpoint.host, endpoint.port), 3
                )
                if not addresses or any(
                    not ipaddress.ip_address(item[4][0]).is_global for item in addresses
                ):
                    continue
            self.endpoints[endpoint.id] = endpoint
            self.tasks.add(asyncio.create_task(self.maintain(endpoint)))

    async def discover_helpers(self, value, gateway):
        if not self.virtual_enabled or gateway in self.virtual:
            return
        available = set(i for i in value.get("virtual_peers", [])[:128] if isinstance(i, str))
        for ident in available:
            previous = self.virtual.get(ident)
            if previous and previous != gateway:
                link = self.links.get(previous)
                if not link or link.is_closed():
                    self.virtual[ident] = gateway
        for ident, via in list(self.virtual.items()):
            if via == gateway and ident not in available:
                self.virtual.pop(ident, None)
                self.endpoints.pop(ident, None)
        candidates = [
            i
            for i in value.get("virtual_peers", [])[:128]
            if isinstance(i, str)
            and NODE.fullmatch(i)
            and i != self.id
            and i not in self.revoked
            and i not in self.endpoints
        ]
        candidates.sort(key=lambda i: hashlib.sha256((self.id + i).encode()).digest())
        for ident in candidates:
            if len(self.endpoints) >= 8:
                break
            self.virtual[ident] = gateway
            endpoint = Endpoint(ident, ident + SUFFIX, 443)
            self.endpoints[ident] = endpoint

    async def maintain(self, endpoint):
        delay = 0.2
        failures = 0
        while not self.closing:
            connection = None
            try:
                connection = await self.connect(endpoint)
                if self.backend_port or (self.help_network and self.virtual_enabled):
                    await connection.forward_remote_port(
                        self.id + SUFFIX, 443, "127.0.0.1", self.port
                    )
                self.links[endpoint.id] = connection
                if self.help_network and self.virtual_enabled and endpoint.id not in self.virtual:
                    await connection.run("mesh-help", check=True, timeout=5)
                failures = 0
                if self.advertise and self.help_network:
                    await connection.run(
                        "mesh-announce " + json.dumps(vars(self.advertise)), check=True, timeout=5
                    )
                delay = 0.2
                while not self.closing and not connection.is_closed():
                    result = await connection.run("mesh-status", check=True, timeout=5)
                    status = json.loads(result.stdout)
                    self.relay_status[endpoint.id] = status
                    await self.discover(status)
                    await self.discover_helpers(status, endpoint.id)
                    await asyncio.sleep(2)
            except (OSError, asyncssh.Error, TimeoutError, ValueError, KeyError, TypeError):
                pass
            finally:
                if self.links.get(endpoint.id) is connection:
                    self.links.pop(endpoint.id, None)
                self.relay_status.pop(endpoint.id, None)
                if connection:
                    connection.close()
                    await connection.wait_closed()
            if not self.closing:
                failures += 1
                if failures >= 3 and endpoint not in self.seeds:
                    self.endpoints.pop(endpoint.id, None)
                    self.virtual.pop(endpoint.id, None)
                    return
                self.reconnects += 1
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15)

    async def bridge(self, left_reader, left_writer, right_reader, right_writer):
        async def copy(reader, writer):
            while data := await asyncio.wait_for(reader.read(65536), 60):
                await self.budget.consume(len(data))
                writer.write(data)
                await writer.drain()
            with suppress(OSError):
                writer.write_eof()

        jobs = {
            asyncio.create_task(copy(left_reader, right_writer)),
            asyncio.create_task(copy(right_reader, left_writer)),
        }
        self.flows.update(jobs)
        try:
            done, pending = await asyncio.wait(jobs, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                task.result()
            await asyncio.gather(*pending)
        finally:
            for task in jobs:
                task.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            self.flows.difference_update(jobs)

    async def open_owner(self, target, direct=None):
        """Authenticate the OWNER even when an authenticated relay carries the bytes."""
        if not NODE.fullmatch(target) or target in self.revoked:
            raise ValueError("Invalid or revoked owner")
        direct = direct or (self.endpoints.get(target) if target not in self.virtual else None)
        if direct:
            if direct.id != target:
                raise ValueError("Direct endpoint identity mismatch")
            try:
                return await asyncio.wait_for(self.connect(direct), 12), "direct"
            except (OSError, asyncssh.Error, TimeoutError):
                pass

        def rank(item):
            ident, _ = item
            status = self.relay_status.get(ident, {})
            load = status.get("active_transfers", 0) / max(1, status.get("max_transfers", 8))
            # Stable distribution across clients, without putting all traffic on seed #1.
            spread = hashlib.sha256((self.id + target + ident).encode()).digest()
            return (ident not in self.virtual, load, spread)

        candidates = dict(self.links)
        candidates.update({ident: None for ident in self.virtual})
        for ident, link in sorted(candidates.items(), key=rank):
            if ident == target:
                continue
            if not self.relay_status.get(ident, {}).get("budget_available", True):
                continue
            helper = None
            try:
                if ident in self.virtual:
                    helper = await asyncio.wait_for(self.connect(self.endpoints[ident]), 12)
                    link = helper
                connection = await asyncio.wait_for(
                    asyncssh.connect(target + SUFFIX, 443, tunnel=link, **self.client_options()), 12
                )
                if helper:

                    async def release(inner=connection, outer=helper):
                        try:
                            await inner.wait_closed()
                        finally:
                            inner.close()
                            await self.close_connection(outer)

                    task = asyncio.create_task(release())
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)
                    helper = None
                return connection, ident
            except (OSError, asyncssh.Error, TimeoutError) as error:
                LOG.debug("Route failed: %s", type(error).__name__)
                continue
            finally:
                if helper:
                    await self.close_connection(helper)
        raise ConnectionError("No authenticated route to owner")

    def snapshot(self):
        return {
            "id": self.id,
            "status": "connected" if self.links else "waiting",
            "relays": sorted(self.links),
            "routes": {
                ident: {
                    "kind": "via_gateway" if ident in self.virtual else "direct",
                    "gateway": self.virtual.get(ident),
                }
                for ident in self.links.keys() | self.virtual.keys()
            },
            "available_helpers": sorted(self.helpers),
            "forwarding": dict(self.forwarding),
            "served_nodes": sorted(self.owners),
            "help_network": self.help_network,
            "active_transfers": self.active,
            "relay_bytes_today": self.budget.used,
            "relay_daily_limit": self.budget.daily,
            "relay_bytes_per_second": self.budget.rate,
            "reconnects": self.reconnects,
            "listener": {"host": self.host, "port": self.port},
            "detail": "Доступность этого узла из внешней сети ещё не подтверждена.",
        }

    async def close(self):
        self.closing = True
        tasks = self.tasks | self.flows
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for connection in [*self.links.values(), *self.incoming]:
            connection.close()
        await asyncio.gather(
            *(connection.wait_closed() for connection in [*self.links.values(), *self.incoming]),
            return_exceptions=True,
        )
        self.links.clear()
        if self.listener:
            self.listener.close()
            await self.listener.wait_closed()
        self.budget.save()
