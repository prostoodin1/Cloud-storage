import hashlib

from fastapi.testclient import TestClient

from cloud_storage.core.api import create_app
from cloud_storage.core.config import CoreConfig


def test_signup_then_password_login_grants_private_100_gib_space_and_persistent_access(tmp_path):
    app = create_app(CoreConfig(data_directory=tmp_path))
    client = TestClient(app)
    body = {'username': 'portaluser', 'password': 'synthetic-password', 'role': 'admin', 'quota_gib': 9999}
    created = client.post('/v1/auth/signup', json=body)
    assert created.status_code == 201
    assert created.json()['quota_bytes'] == 100 * 1024**3
    assert 'device_token' not in created.json()
    assert 'synthetic-password' not in created.text
    user = app.state.runtime.repository.list_users()[0]
    assert user.role == 'member'
    assert client.post('/v1/auth/signup', json=body).status_code == 409
    login = client.post('/v1/auth/sign-in', json=body)
    assert login.status_code == 201
    data = login.json()
    assert data['device']['status'] == 'trusted'
    headers = {'Authorization': 'Bearer ' + data['device_token'], 'X-Cloud-Remote-Session': data['remote_session_token']}
    spaces = client.get('/v1/spaces', headers=headers).json()
    assert len(spaces) == 1 and spaces[0]['quota_bytes'] == 100 * 1024**3
    with app.state.runtime.database.transaction() as connection:
        connection.execute("UPDATE storage_roots SET max_fill_percent=99, min_free_bytes=0 WHERE id='default'")
    route = f"/v1/spaces/{spaces[0]['id']}/files/portal.bin"
    payload = b'portal-native-browser-round-trip' * 8192
    sent = client.put(route, headers=headers, content=payload)
    assert sent.status_code == 201
    assert sent.json()['sha256'] == hashlib.sha256(payload).hexdigest()
    assert client.get(route, headers=headers).content == payload
    client.post('/v1/auth/signup', json={**body, 'username': 'otheruser'})
    other = client.post('/v1/auth/sign-in', json={**body, 'username': 'otheruser'}).json()
    assert client.get(route, headers={'Authorization': 'Bearer '+other['device_token']}).status_code == 404
    restarted = create_app(CoreConfig(data_directory=tmp_path))
    assert TestClient(restarted).get(route, headers=headers).content == payload


def test_web_registration_account_password_change_and_native_login_share_one_account(tmp_path):
    app = create_app(CoreConfig(data_directory=tmp_path))
    client = TestClient(app, base_url='https://testserver')
    origin = {'Origin': 'https://testserver'}
    body = {'username': 'webuser', 'password': 'synthetic-password'}
    assert client.post('/v1/web/signup', json=body).status_code == 403
    assert client.post('/v1/web/signup', json=body, headers=origin).status_code == 201
    login = client.post('/v1/web/login', json={**body, 'remember': True}, headers=origin)
    assert login.status_code == 200
    csrf = login.json()['csrf']
    cookie = login.headers['set-cookie'].lower()
    assert 'httponly' in cookie and 'secure' in cookie
    account = client.get('/v1/web/account').json()
    assert account['username'] == 'webuser' and account['password'] is None
    assert account['servers']
    change = {**body, 'username': 'renamed', 'new_password': 'replacement-password'}
    assert client.patch('/v1/web/account', json=change, headers=origin).status_code == 403
    result = client.patch('/v1/web/account', json=change, headers={**origin, 'X-CSRF-Token': csrf})
    assert result.status_code == 200
    assert client.get('/v1/web/session').status_code == 401
    assert client.post('/v1/auth/sign-in', json={**body, 'username': 'renamed'}).status_code == 403
    assert client.post('/v1/auth/sign-in', json={'username': 'renamed', 'password': 'replacement-password'}).status_code == 201


def test_catalog_is_available_before_network_setup_and_registration_can_be_closed(tmp_path):
    app = create_app(CoreConfig(data_directory=tmp_path, cloudflare_enabled=True))
    public = TestClient(app, base_url='http://127.0.0.1:8769')
    servers = public.get('/v1/public/servers')
    assert servers.status_code == 200 and servers.json()['servers'][0]['quota_gib'] == 100
    assert servers.headers['cache-control'] == 'no-store'
    assert public.get('/v1/admin/portal').status_code == 404
    local = TestClient(app)
    manager = {'Authorization': 'Bearer ' + app.state.runtime.secrets.manager_token}
    assert local.patch('/v1/admin/portal', headers=manager, json={'registration_enabled': False}).status_code == 200
    response = public.post('/v1/auth/signup', json={'username': 'closeduser', 'password': 'synthetic-password'})
    assert response.status_code == 403
    assert public.post('/v1/auth/signup', content=b'x' * 16385).status_code == 413
