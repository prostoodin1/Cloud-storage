import os
import secrets
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtWidgets import QApplication

from cloud_storage.client.directory_ui import parse_invitation
from cloud_storage.client.settings import ClientSettingsStore
from cloud_storage.client.window import ClientWindow
from cloud_storage.core.network_directory import NetworkDirectory
from cloud_storage.core.network_publisher import MembershipStore, NetworkPublisher
from cloud_storage.network_codes import parse_server_code, registration_code, server_code
from cloud_storage.ui.onboarding import AccountDialog, NetworkSetupDialog


def test_publisher_recovers_lost_ack_without_registering_a_second_server(tmp_path, monkeypatch):
    directory = NetworkDirectory(tmp_path / 'hub.db')
    runtime = SimpleNamespace(config=SimpleNamespace(data_directory=tmp_path, server_name='Home'),
                              tunnels=SimpleNamespace(status=lambda _: {'state': 'online', 'public_url': 'https://home.example'}))
    publisher = NetworkPublisher(runtime)
    fail = [True]

    def request(route, payload=None, token='', method=None):
        if route == '/v1/directory/networks':
            return directory.create_network(payload['name'])
        group = route.split('/')[4]
        result = directory.register_server(group, token, payload['name'], payload['url'], payload['server_id'], payload['publisher_token'])
        if fail.pop() if fail else False:
            raise ValueError('Lost response after commit')
        return result

    monkeypatch.setattr('cloud_storage.core.network_publisher.directory_request', request)
    with pytest.raises(ValueError):
        publisher.setup('Family', 'Home')
    saved = publisher.store.load()
    assert saved['publisher_token']
    result = publisher.setup('Family', 'Home')
    assert result['configured']
    assert result['server_id'] == saved['server_id']
    assert 'publisher_token' not in result and 'owner_token' not in result
    client = saved['client_code'].split('.')[2]
    assert len(directory.list_servers(saved['network_id'], client)['servers']) == 1
    if os.name == 'nt':
        assert saved['owner_token'].encode() not in publisher.store.path.read_bytes()
    else:
        assert publisher.store.path.stat().st_mode & 0o777 == 0o600


def test_invitation_bundles_preserve_target_and_reject_cross_network_codes(tmp_path):
    network = 'CSN1.' + 'a' * 32 + '.' + secrets.token_urlsafe(32)
    signup = 'CSA1.' + secrets.token_urlsafe(32)
    code = registration_code(network, 'b' * 32, signup)
    group, token, server, invitation = parse_invitation(code)
    assert (group, server, invitation) == ('a' * 32, 'b' * 32, signup)
    enrollment = 'CSS1.' + 'a' * 32 + '.' + secrets.token_urlsafe(32)
    assert parse_server_code(server_code(enrollment, network)) == (enrollment, network)
    with pytest.raises(ValueError):
        server_code(enrollment.replace('a' * 32, 'c' * 32), network)
    store = MembershipStore(tmp_path / 'client-network.bin')
    store.save({'code': code})
    assert store.load()['code'] == code


def test_owner_wizard_requires_account_and_does_not_claim_missing_internet_ready():
    app = QApplication.instance() or QApplication([])
    dialog = NetworkSetupDialog(None, [], 'Home', {}, False, lambda: None, storage_ready=False)
    dialog.advance()
    assert dialog.pages.currentIndex() == 0
    assert dialog.error.text()
    dialog.have_account.setChecked(True)
    dialog.advance()
    assert dialog.pages.currentIndex() == 1
    dialog.advance()
    assert dialog.pages.currentIndex() == 1 and 'интернет' in dialog.error.text()
    dialog.close()
    app.processEvents()


def test_account_dialog_creates_owner_then_members_without_old_pairing_flow():
    app = QApplication.instance() or QApplication([])
    calls = []
    client = SimpleNamespace(create_user=lambda **kw: calls.append(kw) or {'user': {'username': kw['username'], 'role': kw['role']}})
    for existing, role in (([], 'admin'), ([{'role': 'admin', 'enabled': True}], 'member')):
        dialog = AccountDialog(client, existing)
        dialog.perform = lambda fn, done: done(fn())
        dialog.username.setText('owner')
        dialog.password.setText('synthetic-password')
        dialog.confirmation.setText('synthetic-password')
        dialog.create_account()
        assert calls[-1]['role'] == role and calls[-1]['prepare_access'] is False
        assert dialog.created and not dialog.password.text()
        dialog.close()
    app.processEvents()


def test_desktop_login_uses_selected_profile_not_hidden_address_field(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = ClientSettingsStore(tmp_path)
    profile = store.load()
    profile.server_url = 'https://second.example'
    profile.server_id = 'b' * 32
    profile.network_id = 'a' * 32
    store.save(profile)
    calls = []
    class Api:
        def __init__(self, url, **kw):
            calls.append(url)
        def health(self):
            return {'server_name': 'Second'}
        def login_new_device(self, *args):
            return {'device_token': 'csd_test', 'remote_session_token': 'css_test'}
    monkeypatch.setattr('cloud_storage.client.window.ClientApi', Api)
    window = ClientWindow(store, smoke_test=True)
    window.username.setText('member')
    window.password.setText('synthetic-password')
    window.server_url.setText('https://wrong.example')
    window._start_task = lambda fn, *args: fn()
    window.login_new_device()
    assert calls == ['https://second.example']
    assert store.load().server_id == 'b' * 32
    window.close()
    app.processEvents()
