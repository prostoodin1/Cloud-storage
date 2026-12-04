"""Public onboarding and account portal. Credentials stay on the selected server."""
from __future__ import annotations

import hashlib
from dataclasses import asdict

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr

from cloud_storage.deployment import CLOUD_ORIGIN


class Signup(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: SecretStr = Field(min_length=8, max_length=128)


class Signin(Signup):
    device_name: str = Field(default='Мой компьютер', min_length=1, max_length=100)
    platform: str = Field(default='Desktop', min_length=1, max_length=50)


class PortalPolicy(BaseModel):
    public_listing: bool = False
    registration_enabled: bool = True
    quota_gib: int = Field(default=100, ge=1, le=10240)


class AccountChange(Signup):
    new_password: SecretStr | None = Field(default=None, min_length=8, max_length=128)


def install_portal_routes(app, runtime, require_manager, browser, limiter):
    with runtime.database.connection() as connection:
        connection.execute('CREATE TABLE IF NOT EXISTS portal_policy (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)')
        connection.execute('INSERT OR IGNORE INTO portal_policy VALUES(1, ?)', (PortalPolicy().model_dump_json(),))
        connection.commit()

    def policy():
        with runtime.database.connection() as connection:
            return PortalPolicy.model_validate_json(connection.execute('SELECT body FROM portal_policy WHERE id=1').fetchone()[0])

    def info():
        value = policy()
        origin = runtime.config.cloudflare_public_url or runtime.config.remote_public_url or CLOUD_ORIGIN
        return {'id': hashlib.sha256(origin.rstrip('/').encode()).hexdigest()[:32], 'network_id': 'public',
                'name': runtime.config.server_name, 'url': origin.rstrip('/'), 'online': True,
                'registration': 'open' if value.registration_enabled else 'invitation',
                'quota_gib': value.quota_gib,
                'storage_ready': bool(runtime.storage.storage_readiness()['ready'])}

    def limited(request, username, purpose):
        source = request.client.host if request.client else 'unknown'
        if not limiter.allow(f'{purpose}:{source}') or not limiter.allow(f'{purpose}:user:{username.casefold()}'):
            raise HTTPException(429, 'Слишком много попыток. Повторите позже')

    def signup(body, request):
        limited(request, body.username, 'signup')
        settings = policy()
        if not settings.registration_enabled:
            raise HTTPException(403, 'Регистрация закрыта. Попросите приглашение владельца сервера')
        with runtime.database.connection() as connection:
            if connection.execute('SELECT count(*) FROM users').fetchone()[0] >= 1000:
                raise HTTPException(409, 'Регистрация временно приостановлена: достигнут лимит аккаунтов')
        user, _ = runtime.repository.create_user(username=body.username, display_name=body.username,
            password=body.password.get_secret_value(), quota_bytes=settings.quota_gib * 1024**3, role='member')
        runtime.repository.record_audit(actor_type='user', actor_id=user.id, action='account.registered',
            target_type='user', target_id=user.id, detail='Регистрация через портал',
            remote_address=request.client.host if request.client else '')
        return {'username': user.username, 'quota_bytes': user.quota_bytes, 'message': 'Аккаунт создан. Теперь войдите с выбранными логином и паролем.'}

    @app.get('/v1/portal/server')
    def server_info():
        return info()

    @app.get('/v1/public/servers')
    def servers():
        # Always include the real server hosting this portal, even before a private network is configured.
        own = info()
        others = app.state.network_directory.public_servers()
        return {'servers': [own] + [row for row in others if row['url'] != own['url']]}

    @app.get('/v1/admin/portal', dependencies=[Depends(require_manager)])
    def get_policy():
        return policy()

    @app.patch('/v1/admin/portal', dependencies=[Depends(require_manager)])
    def change_policy(body: PortalPolicy):
        with runtime.database.transaction() as connection:
            connection.execute('UPDATE portal_policy SET body=? WHERE id=1', (body.model_dump_json(),))
        return body

    @app.post('/v1/auth/signup', status_code=201)
    def native_signup(body: Signup, request: Request):
        return signup(body, request)

    @app.post('/v1/web/signup', status_code=201)
    def web_signup(body: Signup, request: Request):
        browser.allowed(request)
        browser.check_origin(request)
        return signup(body, request)

    @app.post('/v1/auth/sign-in', status_code=201)
    def signin(body: Signin, request: Request):
        limited(request, body.username, 'signin')
        result = runtime.repository.request_device_login(username=body.username,
            password=body.password.get_secret_value(), device_name=body.device_name, platform=body.platform,
            remote_address=request.client.host if request.client else '')
        device = runtime.repository.set_device_status(result.device.id, 'trusted')
        session, expires = runtime.repository.credentials.issue_remote_session(device.user_id, device.id,
            password_version=runtime.repository.user_password_version(device.user_id), ttl_seconds=30 * 86400)
        return {'device': asdict(device), 'device_token': result.device_token,
                'remote_session_token': session, 'remote_session_expires_at': expires}

    @app.get('/v1/web/account')
    def account(request: Request):
        device = browser.authenticate(request)
        user = runtime.repository.get_user(device.user_id)
        return {'username': user.username, 'quota_bytes': user.quota_bytes,
                'servers': [info()], 'password': None}

    @app.patch('/v1/web/account')
    def change_account(body: AccountChange, request: Request):
        device = browser.authenticate(request)
        user = runtime.repository.change_own_credentials(user_id=device.user_id, device_id=device.id,
            username=body.username, current_password=body.password.get_secret_value(),
            new_password=body.new_password.get_secret_value() if body.new_password else None)
        return {'username': user.username, 'message': 'Данные изменены. Введите новый пароль в приложениях при следующем входе.'}

    app.state.portal_policy = policy
    app.state.network_publisher.portal_policy = policy
