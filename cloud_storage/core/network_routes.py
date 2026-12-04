from __future__ import annotations

import time
from dataclasses import asdict

from fastapi import Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr
from starlette.responses import JSONResponse

from cloud_storage.core.network_directory import NetworkDirectory
from cloud_storage.core.network_publisher import NetworkPublisher
from cloud_storage.core.registration import RegistrationInvitations, invitation_hash
from cloud_storage.network_codes import registration_code


class DirectoryBodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '')
        protected = path.startswith('/v1/directory/') or path.startswith('/v1/admin/network') or path in ('/v1/auth/register', '/v1/auth/signup', '/v1/auth/sign-in', '/v1/web/signup', '/v1/web/account', '/v1/public/servers', '/v1/portal/server')
        if scope['type'] != 'http' or not protected:
            return await self.app(scope, receive, send)
        async def no_cache(message):
            if message['type'] == 'http.response.start':
                headers = [(key, value) for key, value in message.get('headers', []) if key.lower() not in (b'cache-control', b'vary')]
                message = {**message, 'headers': headers + [(b'cache-control', b'no-store'), (b'vary', b'Authorization')]}
            await send(message)
        if scope.get('method') != 'POST':
            return await self.app(scope, receive, no_cache)
        messages, size = [], 0
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            size += len(message.get('body', b''))
            if size > 16 * 1024:
                return await JSONResponse({'detail': 'Данные приглашения слишком большие'}, status_code=413)(scope, receive, no_cache)
            messages.append(message)
            if not message.get('more_body', False):
                break
        index = 0
        async def replay():
            nonlocal index
            if index < len(messages):
                message = messages[index]
                index += 1
                return message
            return await receive()
        return await self.app(scope, replay, no_cache)


class NetworkCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class ServerEntry(BaseModel):
    public_listing: bool = False
    registration_open: bool = False
    quota_gib: int = Field(default=100, ge=1, le=10240)
    name: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=2048)
    server_id: str = Field(default='', max_length=32)
    publisher_token: SecretStr = SecretStr('')


class NetworkSetup(BaseModel):
    name: str = Field(default='Моя сеть', min_length=1, max_length=80)
    server_name: str = Field(min_length=1, max_length=80)
    server_invite: SecretStr = SecretStr('')



class RegistrationInviteCreate(BaseModel):
    ttl_seconds: int = Field(default=86400, ge=300, le=604800)
    quota_gib: int = Field(default=1, ge=1, le=10240)


class AccountRegistration(BaseModel):
    invitation: SecretStr
    username: str = Field(min_length=3, max_length=32)
    password: SecretStr = Field(min_length=8, max_length=128)
    display_name: str = Field(default='', max_length=80)
    device_name: str = Field(min_length=1, max_length=100)
    platform: str = Field(min_length=1, max_length=50)


def install_network_routes(app, runtime, require_manager, creation_limiter):
    app.add_middleware(DirectoryBodyLimit)
    directory = NetworkDirectory(runtime.config.data_directory / 'network-directory.db')
    publisher = NetworkPublisher(runtime)
    app.state.network_directory = directory
    app.state.network_publisher = publisher

    def token(header):
        if not header or not header.startswith('Bearer ') or len(header) > 256:
            raise HTTPException(404, 'Сеть или приглашение не найдены')
        return header[7:]

    def perform(function, *args):
        try:
            return function(*args)
        except PermissionError as error:
            raise HTTPException(404, 'Сеть или приглашение не найдены') from error
        except ValueError as error:
            raise HTTPException(400, str(error)) from error

    @app.post('/v1/directory/networks', status_code=201)
    def create_network(body: NetworkCreate, request: Request):
        source = request.client.host if request.client else 'unknown'
        if not creation_limiter.allow('network-create:' + source):
            raise HTTPException(429, 'Слишком много новых сетей. Повторите позже')
        return perform(directory.create_network, body.name)

    @app.get('/v1/directory/networks/{network_id}/servers')
    def list_servers(network_id: str, authorization: str | None = Header(default=None)):
        return perform(directory.list_servers, network_id, token(authorization))

    @app.post('/v1/directory/networks/{network_id}/server-invitations', status_code=201)
    def server_invite(network_id: str, authorization: str | None = Header(default=None)):
        return perform(directory.create_server_invite, network_id, token(authorization))

    @app.post('/v1/directory/networks/{network_id}/servers', status_code=201)
    def register_server(network_id: str, body: ServerEntry, authorization: str | None = Header(default=None)):
        return perform(directory.register_server, network_id, token(authorization), body.name, body.url,
                       body.server_id, body.publisher_token.get_secret_value())

    @app.post('/v1/directory/networks/{network_id}/servers/{server_id}/heartbeat')
    def heartbeat(network_id: str, server_id: str, body: ServerEntry,
                  authorization: str | None = Header(default=None)):
        return perform(directory.heartbeat, network_id, server_id, token(authorization), body.name, body.url, body.public_listing, body.registration_open, body.quota_gib)

    @app.delete('/v1/directory/networks/{network_id}/servers/{server_id}')
    def revoke(network_id: str, server_id: str, authorization: str | None = Header(default=None)):
        return perform(directory.revoke_server, network_id, server_id, token(authorization))

    @app.post('/v1/admin/registration-invitations', dependencies=[Depends(require_manager)], status_code=201)
    def issue_registration(body: RegistrationInviteCreate):
        return RegistrationInvitations(runtime.database).issue(body.ttl_seconds, body.quota_gib)

    @app.post('/v1/auth/register', status_code=201)
    def register_account(body: AccountRegistration, request: Request):
        source = request.client.host if request.client else 'unknown'
        if not creation_limiter.allow('account-register:' + source):
            raise HTTPException(429, 'Слишком много попыток регистрации. Повторите позже')
        code = body.invitation.get_secret_value().strip()
        with runtime.database.connection() as connection:
            row = connection.execute('SELECT quota_bytes FROM registration_invitations WHERE code_hash=? AND consumed=0 AND expires>?',
                                     (invitation_hash(code), int(time.time()))).fetchone()
        if row is None:
            raise HTTPException(422, 'Приглашение использовано или истекло. Попросите владельца выдать новое')
        user, _ = runtime.repository.create_user(
            username=body.username, display_name=body.display_name or body.username,
            quota_bytes=row['quota_bytes'], password=body.password.get_secret_value(), signup_invitation=code,
        )
        login = runtime.repository.request_device_login(username=user.username, password=body.password.get_secret_value(),
            device_name=body.device_name, platform=body.platform, remote_address=source)
        device = runtime.repository.set_device_status(login.device.id, 'trusted')
        session, expires = runtime.repository.credentials.issue_remote_session(user.id, device.id,
            password_version=runtime.repository.user_password_version(user.id), ttl_seconds=30 * 86400)
        runtime.repository.record_audit(actor_type='user', actor_id=user.id, action='registration.completed',
            target_type='device', target_id=device.id, detail='Аккаунт и первое устройство созданы по приглашению владельца', remote_address=source)
        return {'device': asdict(device), 'device_token': login.device_token, 'remote_session_token': session,
                'remote_session_expires_at': expires, 'message': 'Аккаунт создан. Добро пожаловать!'}

    @app.get('/v1/admin/network', dependencies=[Depends(require_manager)])
    def network_status():
        return publisher.summary()

    @app.post('/v1/admin/network/setup', dependencies=[Depends(require_manager)])
    def setup(body: NetworkSetup):
        return perform(publisher.setup, body.name, body.server_name, body.server_invite.get_secret_value())

    @app.post('/v1/admin/network/member-invitation', dependencies=[Depends(require_manager)], status_code=201)
    def invite_member(body: RegistrationInviteCreate):
        state = publisher.summary()
        if not state.get('configured') or not state.get('client_code'):
            raise HTTPException(409, 'Сначала завершите настройку закрытой сети')
        invite = RegistrationInvitations(runtime.database).issue(body.ttl_seconds, body.quota_gib)
        return {'code': registration_code(state['client_code'], state['server_id'], invite['code']),
                'expires_at': invite['expires_at']}

    @app.post('/v1/admin/network/server-invitation', dependencies=[Depends(require_manager)])
    def invite_server():
        return perform(publisher.server_invite)
