"""Real browser onboarding against an isolated, disposable local server."""
import socket
import threading
import time

import pytest
import uvicorn

from cloud_storage.core.api import create_app
from cloud_storage.core.config import CoreConfig


def test_browser_signup_login_cabinet_password_change(tmp_path):
    playwright = pytest.importorskip('playwright.sync_api')
    from pathlib import Path
    edge = Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe')
    if not edge.exists():
        pytest.skip('Local Edge visual verification requires Windows Edge')
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    app = create_app(CoreConfig(data_directory=tmp_path / 'server', port=port))
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='critical', access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(.05)
    assert server.started
    try:
        with playwright.sync_playwright() as runtime:
            browser = runtime.chromium.launch(executable_path=str(edge), headless=True)
            page = browser.new_page(viewport={'width': 1440, 'height': 1050})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(f'http://127.0.0.1:{port}/', wait_until='networkidle')
            assert page.locator('#home').is_visible()
            assert page.locator('#public-servers .server-row').count() == 1
            screenshots = Path(__file__).resolve().parents[3] / 'work' / 'b14-preview'
            screenshots.mkdir(exist_ok=True)
            page.screenshot(path=str(screenshots / 'website-home.png'), full_page=True)
            page.click('#home-register')
            page.fill('#signup-username', 'browserqa')
            page.fill('#signup-password', 'synthetic-password')
            page.fill('#signup-repeat', 'synthetic-password')
            page.click('#signup-submit')
            page.locator('#login').wait_for(state='visible')
            assert page.input_value('#username') == 'browserqa'
            page.fill('#password', 'synthetic-password')
            page.click('#login-button')
            page.locator('#workspace').wait_for(state='visible')
            playwright.expect(page.locator('#quota')).to_contain_text('100')
            page.click('#account-open')
            page.locator('#account-panel').wait_for(state='visible')
            page.screenshot(path=str(screenshots / 'website-account.png'), full_page=True)
            page.fill('#account-current', 'synthetic-password')
            page.fill('#account-next', 'replacement-password')
            page.fill('#account-repeat', 'replacement-password')
            page.locator('#account-form button').click()
            page.locator('#login').wait_for(state='visible')
            page.fill('#password', 'replacement-password')
            page.click('#login-button')
            page.locator('#workspace').wait_for(state='visible')
            assert errors == []
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()
