"""Real browser + real identity HTTP service; isolated fake mail and CAPTCHA.

No production email, no real CAPTCHA solving, no production accounts or files.
"""
import socket
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import expect, sync_playwright

from cloud_storage.identity.app import IdentityConfig, create_app
from cloud_storage.identity.crypto import totp
from cloud_storage.identity.store import now


def main():
    mail=[]
    output=Path(__file__).resolve().parents[4]/'work/identity-preview'
    output.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='cloud-identity-browser-') as folder:
        sock=socket.socket()
        sock.bind(('127.0.0.1',0))
        origin='http://127.0.0.1:'+str(sock.getsockname()[1])
        app=create_app(IdentityConfig(Path(folder),origin,frozenset({'browser@example.com'}),
            lambda *args:mail.append(args),lambda value,ip,action:value=='isolated-browser-token','isolated-browser-key'))
        server=uvicorn.Server(uvicorn.Config(app,log_level='critical',access_log=False))
        thread=threading.Thread(target=lambda:server.run(sockets=[sock]),daemon=True)
        thread.start()
        while not server.started:
            time.sleep(.01)
        try:
            with sync_playwright() as runtime:
                browser=runtime.chromium.launch(executable_path='C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless=True)
                page=browser.new_page(viewport={'width':1440,'height':1000})
                errors=[]
                page.on('pageerror',lambda error:errors.append(str(error)))
                page.route('https://challenges.cloudflare.com/**',lambda route:route.fulfill(content_type='text/javascript',body="window.turnstile={render:(selector,options)=>{document.querySelector(selector).textContent='Изолированная проверка теста';options.callback('isolated-browser-token');return 1;},remove:()=>{},reset:()=>{}};"))
                page.goto(origin+'/account/')
                page.click('#show-register')
                page.fill('#email','browser@example.com')
                page.fill('#name','Тестовый владелец')
                page.fill('#password','browser-password-private-test')
                page.click('#submit')
                expect(page.locator('#status')).to_contain_text('письмо')
                assert len(mail)==1
                page.goto(mail[0][2])
                expect(page.locator('#servers')).to_be_visible()
                expect(page.locator('#server-list')).to_contain_text('пока нет серверов')
                page.screenshot(path=str(output/'desktop.png'),full_page=True)
                page.click('#settings')
                page.fill('#mfa-password','browser-password-private-test')
                page.click('#setup-mfa')
                expect(page.locator('#mfa-secret')).not_to_have_text('')
                secret=page.locator('#mfa-secret').inner_text()
                page.fill('#mfa-code',totp(secret,now()//30))
                page.click('#mfa-form button')
                expect(page.locator('#recovery-codes')).to_contain_text('Сохраните коды')
                page.click('#home')
                page.set_viewport_size({'width':390,'height':844})
                page.screenshot(path=str(output/'mobile.png'),full_page=True)
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert not errors,errors
                browser.close()
                print('Passed: real HTTP registration, confirmation, automatic browser session, dashboard, MFA, desktop/mobile layouts. Mail/CAPTCHA isolated; no JS errors.')
        finally:
            server.should_exit=True
            thread.join(timeout=10)
            sock.close()


if __name__=='__main__':
    main()
