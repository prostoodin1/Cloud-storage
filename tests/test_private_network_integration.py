import hashlib

from fastapi.testclient import TestClient

from cloud_storage.client.directory_ui import parse_invitation
from cloud_storage.core.api import create_app
from cloud_storage.core.config import CoreConfig
from cloud_storage.network_codes import parse_server_code


def test_two_servers_join_one_private_directory_and_invited_account_transfers_only_on_target(tmp_path, monkeypatch):
    apps = [create_app(CoreConfig(data_directory=tmp_path / name, cloudflare_enabled=True)) for name in ('one', 'two')]
    local = [TestClient(app) for app in apps]
    public = [TestClient(app, base_url='http://127.0.0.1:8769') for app in apps]
    managers = [{'Authorization': 'Bearer ' + app.state.runtime.secrets.manager_token} for app in apps]

    def request(route, payload=None, token='', method=None):
        response = public[0].request(method or ('POST' if payload is not None else 'GET'), route,
                                     json=payload, headers={'Authorization': 'Bearer ' + token} if token else {})
        assert response.is_success, response.text
        return response.json()

    monkeypatch.setattr('cloud_storage.core.network_publisher.directory_request', request)
    for index, app in enumerate(apps):
        monkeypatch.setattr(app.state.network_publisher, 'endpoint', lambda index=index: f'https://server-{index}.example')
        with app.state.runtime.database.transaction() as connection:
            connection.execute("UPDATE storage_roots SET min_free_bytes=0, max_fill_percent=99 WHERE id='default'")
    first = local[0].post('/v1/admin/network/setup', headers=managers[0], json={'name': 'Family', 'server_name': 'Home'})
    assert first.status_code == 200
    invitation = local[0].post('/v1/admin/network/server-invitation', headers=managers[0]).json()['code']
    assert parse_server_code(invitation)[1] == first.json()['client_code']
    second = local[1].post('/v1/admin/network/setup', headers=managers[1], json={
        'name': 'Family', 'server_name': 'Studio', 'server_invite': invitation,
    })
    assert second.status_code == 200
    code = local[1].post('/v1/admin/network/member-invitation', headers=managers[1], json={'quota_gib': 1}).json()['code']
    group, token, target, signup = parse_invitation(code)
    listing = public[0].get(f'/v1/directory/networks/{group}/servers', headers={'Authorization': 'Bearer ' + token})
    assert listing.status_code == 200 and len(listing.json()['servers']) == 2
    assert target == second.json()['server_id']
    assert listing.headers['cache-control'] == 'no-store'
    assert public[0].get('/v1/admin/network', headers=managers[0]).status_code == 404
    body = {'invitation': signup, 'username': 'member', 'password': 'synthetic-password', 'device_name': 'Android QA', 'platform': 'Android'}
    assert public[0].post('/v1/auth/register', json=body).status_code == 422
    registered = public[1].post('/v1/auth/register', json=body)
    assert registered.status_code == 201
    result = registered.json()
    headers = {'Authorization': 'Bearer ' + result['device_token'], 'X-Cloud-Remote-Session': result['remote_session_token']}
    assert public[0].get('/v1/spaces', headers=headers).status_code in (401, 403, 422)
    space = public[1].get('/v1/spaces', headers=headers).json()[0]['id']
    payload = bytes(range(256)) * 4096
    route = f'/v1/spaces/{space}/files/camera-test.bin'
    uploaded = public[1].put(route, headers=headers, content=payload)
    assert uploaded.status_code == 201, uploaded.text
    assert uploaded.json()['sha256'] == hashlib.sha256(payload).hexdigest()
    assert public[1].get(route, headers=headers).content == payload
    assert public[1].post('/v1/auth/register', json=body).status_code == 422
    restarted = create_app(CoreConfig(data_directory=tmp_path / 'two', cloudflare_enabled=True))
    assert restarted.state.network_publisher.summary()['configured']
    assert TestClient(restarted, base_url='http://127.0.0.1:8769').get(route, headers=headers).content == payload
