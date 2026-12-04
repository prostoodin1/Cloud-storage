import os
import socket
import threading
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import uvicorn
from PySide6.QtWidgets import QApplication, QMessageBox

from cloud_storage.client.settings import ClientSettingsStore
from cloud_storage.client.window import ClientWindow
from cloud_storage.core.api import create_app
from cloud_storage.core.config import CoreConfig


def test_real_desktop_registration_then_login_opens_personal_files(tmp_path, monkeypatch):
    qt = QApplication.instance() or QApplication([])
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    app = create_app(CoreConfig(data_directory=tmp_path / 'server', port=port))
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='critical', access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    messages = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: messages.append(str(args[2])))
    monkeypatch.setattr(QMessageBox, 'information', lambda *args: None)
    window = ClientWindow(ClientSettingsStore(tmp_path / 'client'), smoke_test=True)

    def wait(predicate):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            qt.processEvents()
            if predicate():
                return
            time.sleep(.02)
        raise AssertionError('Desktop operation did not finish: ' + repr(messages))

    try:
        wait(lambda: server.started)
        window.select_catalog_server({'id': 'a'*32, 'network_id': 'public', 'name': 'QA',
            'url': f'http://127.0.0.1:{port}', 'registration': 'open', 'signup': ''})
        window.toggle_registration(True)
        window.username.setText('desktopqa')
        window.password.setText('synthetic-password')
        window.signup_repeat.setText('synthetic-password')
        window.register_new_account()
        wait(lambda: window.signup_button.isEnabled() and 'Аккаунт создан' in window.connection_detail.text())
        assert not window.token
        window.password.setText('synthetic-password')
        window.login_new_device()
        wait(lambda: window.api is not None and window.space_selector.count() > 0)
        assert window.profile.device_status == 'trusted'
        assert window.stack.currentWidget() is window.files_page
        assert window.token and window.remote_session
        assert messages == []
    finally:
        window.close()
        qt.processEvents()
        server.should_exit = True
        thread.join(timeout=10)
