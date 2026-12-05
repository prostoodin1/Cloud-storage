"""Isolated UI check; a mocked test widget never calls production Turnstile."""
import functools
import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright, expect

root = Path(__file__).resolve().parents[1]
output = root.parents[2] / 'work' / 'captcha-site-preview'
output.mkdir(exist_ok=True)


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(QuietHandler, directory=str(root / 'public')))
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
origin = f'http://127.0.0.1:{server.server_port}'
received = []
server_online = True
try:
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path='C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe', headless=True)
        page = browser.new_page(viewport={'width': 1440, 'height': 1050})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))

        def api(route):
            path = route.request.url.split(origin)[-1]
            body, status = {}, 200
            if path == '/v1/site/captcha':
                body = {'enabled': True, 'sitekey': 'isolated-test-key'}
            elif path == '/v1/web/session':
                body, status = {'detail': 'Войдите в аккаунт'}, 401
            elif path == '/v1/site/servers':
                body = {'servers': [{'name': 'Тестовый сервер QA', 'url': 'https://qa.example', 'online': server_online, 'registration': 'open', 'quota_gib': 100, 'storage_ready': True, 'status_source': 'health'}]}
            elif path == '/v1/portal/server':
                body = {'name': 'Тестовый сервер QA', 'registration': 'open', 'quota_gib': 100}
            elif path == '/v1/web/signup':
                received.append(route.request.post_data_json)
                body = {'username': 'qauser', 'message': 'Аккаунт создан. Теперь войдите.'}
            route.fulfill(status=status, json=body)

        page.route(origin + '/v1/**', api)
        page.route('https://challenges.cloudflare.com/**', lambda route: route.fulfill(content_type='text/javascript', body="""
            window.turnstile={render:(selector,options)=>{
                const node=document.querySelector(selector);node.textContent='Тестовый виджет защиты';
                options.callback('isolated-test-token');return options.action;
            },reset:()=>{window.captchaTestResets=(window.captchaTestResets||0)+1;}};
        """))
        page.goto(origin, wait_until='networkidle')
        expect(page.get_by_role('heading', name='Что здесь можно делать')).to_be_visible()
        expect(page.get_by_role('heading', name='Как начать пользоваться')).to_be_visible()
        expect(page.locator('#public-servers')).to_contain_text('Готов к регистрации')
        server_online = False
        page.evaluate('portalServers()')
        expect(page.locator('#public-servers')).to_contain_text('Не в сети')
        expect(page.locator('#public-servers button').first).to_be_disabled()
        server_online = True
        page.evaluate('portalServers()')
        expect(page.locator('#public-servers button').first).to_be_enabled()
        page.screenshot(path=str(output / 'desktop.png'), full_page=True)
        page.click('#home-register')
        expect(page.locator('#captcha-signup-status')).to_have_text('Проверка пройдена. Можно отправить форму.')
        page.fill('#signup-username', 'qauser')
        page.fill('#signup-password', 'synthetic-password')
        page.fill('#signup-repeat', 'synthetic-password')
        page.click('#signup-submit')
        page.locator('#login').wait_for(state='visible')
        assert received[0]['captcha_token'] == 'isolated-test-token'
        expect(page.locator('#captcha-login-status')).to_have_text('Проверка пройдена. Можно отправить форму.')
        page.screenshot(path=str(output / 'login-test-widget.png'), full_page=True)
        page.click('#login-back')
        page.set_viewport_size({'width': 390, 'height': 844})
        page.screenshot(path=str(output / 'mobile.png'), full_page=True)
        assert errors == [], errors
        browser.close()
        print(json.dumps({'browser': 'passed', 'signup_token_sent': True, 'javascript_errors': errors, 'viewports': ['1440x1050', '390x844']}))
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
