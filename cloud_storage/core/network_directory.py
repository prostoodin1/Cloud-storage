"""Private HTTPS server directory. It is a control plane, not a file-data tunnel."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

SCHEMA = """
CREATE TABLE IF NOT EXISTS networks (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, owner_hash TEXT NOT NULL,
 client_hash TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS network_servers (
 id TEXT PRIMARY KEY, network_id TEXT NOT NULL REFERENCES networks(id) ON DELETE CASCADE,
 name TEXT NOT NULL, url TEXT NOT NULL, publisher_hash TEXT NOT NULL,
 last_seen INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS server_enrollments (
 hash TEXT PRIMARY KEY, network_id TEXT NOT NULL REFERENCES networks(id) ON DELETE CASCADE,
 expires INTEGER NOT NULL, consumed INTEGER NOT NULL DEFAULT 0);
"""


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def parse_network_code(code: str, prefix: str = 'CSN1') -> tuple[str, str]:
    if not isinstance(code, str) or len(code) > 160:
        raise ValueError('Приглашение сети повреждено')
    parts = code.strip().split('.')
    if len(parts) != 3 or parts[0] != prefix or not re.fullmatch(r'[a-f0-9]{32}', parts[1]) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', parts[2]):
        raise ValueError('Нужно приглашение закрытой сети, которое выдал владелец')
    return parts[1], parts[2]


def public_origin(value: str) -> str:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise ValueError('Некорректный адрес сервера') from error
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/') or port not in (None, 443):
        raise ValueError('Для каталога нужен публичный HTTPS-адрес сервера')
    host = parsed.hostname.lower()
    if host == 'localhost' or host.endswith(('.local', '.localhost')) or '.' not in host:
        raise ValueError('Локальный адрес недоступен участникам из других сетей')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError('Локальный адрес нельзя публиковать как интернет-сервер')
    return 'https://' + host + (':443' if port == 443 else '')


def display_name(value: str) -> str:
    value = value.strip()
    if not value or len(value) > 80 or any(ord(char) < 32 for char in value):
        raise ValueError('Название должно содержать от 1 до 80 символов')
    return value


class NetworkDirectory:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as connection:
            connection.executescript(SCHEMA)
            fields = {row[1] for row in connection.execute('PRAGMA table_info(network_servers)')}
            for name, definition in [('public_listing', 'INTEGER NOT NULL DEFAULT 0'), ('registration_open', 'INTEGER NOT NULL DEFAULT 0'), ('quota_gib', 'INTEGER NOT NULL DEFAULT 100')]:
                if name not in fields:
                    connection.execute(f'ALTER TABLE network_servers ADD COLUMN {name} {definition}')

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys=ON')
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
        finally:
            connection.close()

    def _network(self, connection, network_id: str):
        row = connection.execute('SELECT * FROM networks WHERE id=? AND expires>?', (network_id, int(time.time()))).fetchone()
        if row is None:
            raise PermissionError('Сеть не найдена или приглашение больше не действует')
        return row

    def _owner(self, connection, network_id: str, token: str):
        network = self._network(connection, network_id)
        if not hmac.compare_digest(network['owner_hash'], digest(token)):
            raise PermissionError('Недостаточно прав для управления сетью')
        return network

    def create_network(self, name: str) -> dict:
        name = display_name(name)
        now = int(time.time())
        network_id = uuid.uuid4().hex
        owner = secrets.token_urlsafe(32)
        client = secrets.token_urlsafe(32)
        with self.connection() as connection:
            connection.execute('DELETE FROM networks WHERE expires<=?', (now,))
            if connection.execute('SELECT count(*) FROM networks').fetchone()[0] >= 2000:
                raise ValueError('Каталог временно заполнен. Повторите позже')
            connection.execute('INSERT INTO networks VALUES(?,?,?,?,?)', (network_id, name, digest(owner), digest(client), now + 45 * 86400))
        return {'network_id': network_id, 'name': name, 'owner_token': owner,
                'client_code': f'CSN1.{network_id}.{client}'}

    def create_server_invite(self, network_id: str, owner: str) -> dict:
        token = secrets.token_urlsafe(32)
        expires = int(time.time()) + 3600
        with self.connection() as connection:
            self._owner(connection, network_id, owner)
            connection.execute('DELETE FROM server_enrollments WHERE expires<=? OR consumed=1', (int(time.time()),))
            if connection.execute('SELECT count(*) FROM server_enrollments WHERE network_id=?', (network_id,)).fetchone()[0] >= 32:
                raise ValueError('Сначала используйте или дождитесь истечения действующих приглашений серверов')
            connection.execute('INSERT INTO server_enrollments VALUES(?,?,?,0)', (digest(token), network_id, expires))
        return {'code': f'CSS1.{network_id}.{token}', 'expires_at': expires}

    def register_server(self, network_id: str, token: str, name: str, url: str, server_id: str = "", publisher: str = "") -> dict:
        name, url = display_name(name), public_origin(url)
        server_id, publisher = server_id or uuid.uuid4().hex, publisher or secrets.token_urlsafe(32)
        if not re.fullmatch(r"[a-f0-9]{32}", server_id) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", publisher):
            raise ValueError("Некорректный идентификатор сервера")
        now = int(time.time())
        with self.connection() as connection:
            network = self._network(connection, network_id)
            existing = connection.execute('SELECT * FROM network_servers WHERE id=?', (server_id,)).fetchone()
            if existing is not None:
                if existing['network_id'] != network_id or existing['revoked'] or not hmac.compare_digest(existing['publisher_hash'], digest(publisher)):
                    raise PermissionError('Идентификатор сервера уже занят')
                return {'server_id': server_id, 'network_id': network_id, 'publisher_token': publisher,
                        'name': existing['name'], 'url': existing['url'], 'network_name': network['name']}
            if not hmac.compare_digest(network['owner_hash'], digest(token)):
                invite = connection.execute('SELECT * FROM server_enrollments WHERE hash=? AND network_id=? AND expires>? AND consumed=0', (digest(token), network_id, now)).fetchone()
                if invite is None:
                    raise PermissionError('Нужно приглашение для нового сервера от владельца сети')
                claimed = connection.execute('UPDATE server_enrollments SET consumed=1 WHERE hash=? AND consumed=0', (digest(token),))
                if claimed.rowcount != 1:
                    raise PermissionError('Приглашение сервера уже использовано')
            if connection.execute('SELECT count(*) FROM network_servers WHERE network_id=?', (network_id,)).fetchone()[0] >= 128:
                raise ValueError('Достигнут лимит истории серверов сети')
            if connection.execute('SELECT count(*) FROM network_servers WHERE network_id=? AND revoked=0', (network_id,)).fetchone()[0] >= 32:
                raise ValueError('В одной сети может быть не более 32 серверов')
            connection.execute('INSERT INTO network_servers(id,network_id,name,url,publisher_hash,last_seen,revoked) VALUES(?,?,?,?,?,?,0)', (server_id, network_id, name, url, digest(publisher), now))
            connection.execute('UPDATE networks SET expires=? WHERE id=?', (now + 45 * 86400, network_id))
        return {'server_id': server_id, 'network_id': network_id, 'publisher_token': publisher, 'name': name, 'url': url, 'network_name': network['name']}

    def heartbeat(self, network_id: str, server_id: str, token: str, name: str, url: str, public_listing: bool = False, registration_open: bool = False, quota_gib: int = 100) -> dict:
        name, url = display_name(name), public_origin(url)
        now = int(time.time())
        with self.connection() as connection:
            self._network(connection, network_id)
            row = connection.execute('SELECT * FROM network_servers WHERE id=? AND network_id=? AND revoked=0', (server_id, network_id)).fetchone()
            if row is None or not hmac.compare_digest(row['publisher_hash'], digest(token)):
                raise PermissionError('Сервер не зарегистрирован в этой сети')
            connection.execute('UPDATE network_servers SET name=?,url=?,last_seen=?,public_listing=?,registration_open=?,quota_gib=? WHERE id=?', (name, url, now, int(public_listing), int(registration_open), max(1,min(quota_gib,10240)), server_id))
            connection.execute('UPDATE networks SET expires=? WHERE id=?', (now + 45 * 86400, network_id))
        return {'ok': True}

    def list_servers(self, network_id: str, client: str) -> dict:
        now = int(time.time())
        with self.connection() as connection:
            network = self._network(connection, network_id)
            if not hmac.compare_digest(network['client_hash'], digest(client)):
                raise PermissionError('Приглашение сети недействительно')
            servers = connection.execute('SELECT id,name,url,last_seen FROM network_servers WHERE network_id=? AND revoked=0 ORDER BY name,id', (network_id,)).fetchall()
        return {'network_id': network_id, 'name': network['name'], 'servers': [
            {'id': row['id'], 'name': row['name'], 'url': row['url'], 'online': row['last_seen'] >= now - 180,
             'last_seen': row['last_seen'], 'registration': 'invitation'} for row in servers]}

    def revoke_server(self, network_id: str, server_id: str, owner: str) -> dict:
        with self.connection() as connection:
            self._owner(connection, network_id, owner)
            connection.execute('UPDATE network_servers SET revoked=1 WHERE id=? AND network_id=?', (server_id, network_id))
        return {'ok': True}

    def public_servers(self):
        now = int(time.time())
        with self.connection() as connection:
            rows = connection.execute('SELECT s.id,s.name,s.url,s.last_seen,s.registration_open,s.quota_gib FROM network_servers s JOIN networks n ON n.id=s.network_id WHERE s.revoked=0 AND s.public_listing=1 AND n.expires>? ORDER BY s.name LIMIT 100', (now,)).fetchall()
        return [{'id': row['id'], 'network_id': 'public', 'name': row['name'], 'url': row['url'],
                 'online': row['last_seen'] >= now-180, 'registration': 'open' if row['registration_open'] else 'invitation',
                 'quota_gib': row['quota_gib']} for row in rows]
