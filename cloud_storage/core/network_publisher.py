"""Outbound directory registration and heartbeat; never publishes file credentials."""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from cloud_storage.core.network_directory import parse_network_code, public_origin
from cloud_storage.deployment import CLOUD_ORIGIN
from cloud_storage.network_codes import parse_server_code, server_code


class MembershipStore:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict:
        if not self.path.exists():
            return {}
        raw = self.path.read_bytes()
        if os.name == 'nt':
            import win32crypt
            raw = win32crypt.CryptUnprotectData(raw, None, None, None, 0)[1]
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('Повреждены настройки закрытой сети')
        return data

    def save(self, data: dict):
        raw = json.dumps(data, ensure_ascii=False).encode()
        if os.name == 'nt':
            import win32crypt
            protected = win32crypt.CryptProtectData(raw, 'Cloud Storage private network', None, None, None, 0)
            raw = protected[1] if isinstance(protected, tuple) else protected
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix='network-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if os.name != 'nt':
                os.chmod(temp, 0o600)
            os.replace(temp, self.path)
        finally:
            Path(temp).unlink(missing_ok=True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def directory_request(route: str, payload: dict | None = None, token: str = '', method: str | None = None) -> dict:
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    from http.client import HTTPSConnection
    from urllib.parse import urlsplit
    origin = urlsplit(CLOUD_ORIGIN)
    if not route.startswith('/v1/') or route.startswith('//'):
        raise ValueError('Некорректный запрос каталога')
    connection = HTTPSConnection(origin.hostname, origin.port or 443, timeout=12)
    try:
        connection.request(method or ('POST' if payload is not None else 'GET'), route,
            body=json.dumps(payload).encode() if payload is not None else None, headers=headers)
        response = connection.getresponse()
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError('Ответ каталога слишком большой')
        if response.status >= 300:
            raise ValueError('Каталог отклонил запрос. Проверьте приглашение или повторите позже')
        return json.loads(raw)
    except OSError as error:
        raise ValueError('Каталог сетей временно недоступен. Проверьте интернет') from error
    finally:
        connection.close()



class NetworkPublisher:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = MembershipStore(runtime.config.data_directory / 'network-membership.bin')
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self.error = ''

    def endpoint(self) -> str:
        for provider in ('cloudflare', 'zrok'):
            status = self.runtime.tunnels.status(provider)
            if status.get('state') == 'online' and status.get('public_url'):
                return public_origin(status['public_url'])
        if self.runtime.config.remote_enabled and self.runtime.config.remote_public_url:
            return public_origin(self.runtime.config.remote_public_url)
        raise ValueError('Сначала включите интернет-доступ сервера и дождитесь статуса «Доступен»')

    def summary(self) -> dict:
        try:
            data = self.store.load()
        except Exception:
            return {'configured': False, 'error': 'Не удалось прочитать защищённые настройки сети'}
        return {key: data.get(key, '') for key in ('network_id', 'name', 'server_id', 'server_name', 'url', 'client_code')} | {
            'configured': bool(data.get('registered')), 'owner': bool(data.get('owner_token')), 'error': self.error}

    def setup(self, name: str, server_name: str, server_invite: str = '') -> dict:
        with self.lock:
            url = self.endpoint()
            data = self.store.load()
            if data.get('publisher_token') and data.get('registered'):
                raise ValueError('Сервер уже подключён к сети')
            if not data.get('network_id'):
                if server_invite:
                    enrollment, client_code = parse_server_code(server_invite)
                    network_id, token = parse_network_code(enrollment, 'CSS1')
                    data = {'network_id': network_id, 'name': name, 'owner_token': '',
                            'enrollment_token': token, 'client_code': client_code}
                else:
                    data = directory_request('/v1/directory/networks', {'name': name})
                data['server_id'] = uuid.uuid4().hex
                data['publisher_token'] = secrets.token_urlsafe(32)
                self.store.save(data)
            network_id = data['network_id']
            token = data.get('owner_token') or data['enrollment_token']
            registered = directory_request(f'/v1/directory/networks/{network_id}/servers',
                {'name': server_name, 'url': url, 'server_id': data['server_id'],
                 'publisher_token': data['publisher_token']}, token)
            data.update(registered)
            data['name'] = registered['network_name']
            data['server_name'] = server_name
            data['registered'] = True
            data.pop('enrollment_token', None)
            self.store.save(data)
            self.error = ''
            return self.summary()

    def server_invite(self) -> dict:
        with self.lock:
            data = self.store.load()
            if not data.get('owner_token'):
                raise ValueError('Приглашение нового сервера создаёт владелец сети')
            invitation = directory_request(f"/v1/directory/networks/{data['network_id']}/server-invitations", {}, data['owner_token'])
            if data.get("client_code"):
                invitation["code"] = server_code(invitation["code"], data["client_code"])
            return invitation

    def heartbeat(self):
        with self.lock:
            data = self.store.load()
            if not data.get('registered'):
                return
            url = self.endpoint()
            policy = getattr(self, 'portal_policy', lambda: None)()
            payload = {'name': data.get('server_name') or self.runtime.config.server_name, 'url': url}
            if policy is not None:
                payload.update(public_listing=policy.public_listing, registration_open=policy.registration_enabled, quota_gib=policy.quota_gib)
            directory_request(f"/v1/directory/networks/{data['network_id']}/servers/{data['server_id']}/heartbeat", payload, data['publisher_token'])
            if url != data.get('url'):
                data['url'] = url
                self.store.save(data)
            self.error = ''

    def start(self):
        if self.thread is not None:
            return
        def run():
            while not self.stop_event.is_set():
                try:
                    self.heartbeat()
                except Exception:
                    self.error = 'Сервер пока не подтверждён в каталоге. Проверьте интернет-доступ'
                self.stop_event.wait(60)
        self.thread = threading.Thread(target=run, daemon=True, name='network-directory-heartbeat')
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=15)
