"""Isolated UI check; a mocked test widget never calls production Turnstile."""

import functools
import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

root = Path(__file__).resolve().parents[1]
output = root.parents[2] / "work" / "captcha-site-preview"
output.mkdir(exist_ok=True)


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(
    ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(root / "public"))
)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
origin = f"http://127.0.0.1:{server.server_port}"
received = []
server_online = True
registration = "open"
auth = {"signed_in": False}
try:
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(
            executable_path="C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
            headless=True,
        )
        page = browser.new_page(viewport={"width": 1440, "height": 1050})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def api(route):
            path = route.request.url.split(origin)[-1]
            body, status = {}, 200
            if path == "/v1/site/captcha":
                body = {"enabled": True, "sitekey": "isolated-test-key"}
            elif path == "/v1/web/session":
                if auth["signed_in"]:
                    body = {"device": {"user_id": "qauser"}, "csrf": "isolated-csrf"}
                else:
                    body, status = {"detail": "Войдите в аккаунт"}, 401
            elif path == "/v1/web/login":
                received.append(route.request.post_data_json)
                auth["signed_in"] = True
                body = {"csrf": "isolated-csrf"}
            elif path == "/v1/spaces":
                body = [
                    {
                        "id": "personal",
                        "name": "Мои файлы",
                        "quota_bytes": 107374182400,
                        "used_bytes": 0,
                        "can_upload": True,
                    }
                ]
            elif path.startswith("/v1/spaces/personal/entries"):
                body = []
            elif path == "/v1/site/servers":
                body = {
                    "servers": [
                        {
                            "name": "Тестовый сервер QA",
                            "url": origin,
                            "online": server_online,
                            "registration": registration,
                            "quota_gib": 100,
                            "storage_ready": True,
                            "status_source": "health",
                        }
                    ]
                }
            elif path == "/v1/portal/server":
                body = {"name": "Тестовый сервер QA", "registration": "open", "quota_gib": 100}
            elif path == "/v1/web/signup":
                received.append(route.request.post_data_json)
                body = {"username": "qauser", "message": "Аккаунт создан. Теперь войдите."}
            route.fulfill(status=status, json=body)

        page.route(origin + "/v1/**", api)
        page.route(
            "https://challenges.cloudflare.com/**",
            lambda route: route.fulfill(
                content_type="text/javascript",
                body="""
            window.turnstile={render:(selector,options)=>{
                const node=document.querySelector(selector);node.textContent='Тестовый виджет защиты';
                options.callback('isolated-test-token');return options.action;
            },reset:()=>{window.captchaTestResets=(window.captchaTestResets||0)+1;}};
        """,
            ),
        )
        page.goto(origin, wait_until="networkidle")
        expect(page.get_by_role("heading", name="Что здесь можно делать")).to_be_visible()
        expect(page.get_by_role("heading", name="Как начать пользоваться")).to_be_visible()
        expect(page.locator("#public-servers")).to_contain_text("Готов к регистрации")
        server_online = False
        page.evaluate("portalServers()")
        expect(page.locator("#public-servers")).to_contain_text("Не в сети")
        page.locator("#public-servers button").first.click()
        expect(page.locator("#access-login")).to_be_disabled()
        page.click("#access-back")
        server_online = True
        page.evaluate("portalServers()")
        expect(page.locator("#public-servers button").first).to_be_enabled()
        page.locator("#public-servers button").first.click()
        expect(page.locator("#access-name")).to_have_text("Тестовый сервер QA")
        expect(page.locator("#access-register")).to_be_visible()
        registration = "invitation"
        page.evaluate("portalServers()")
        expect(page.locator("#access-register")).to_be_hidden()
        expect(page.locator("#access-invite")).to_be_visible()
        expect(page.locator("#access-login")).to_be_enabled()
        expect(page.locator("#access-help")).to_contain_text("закрытый сервер")
        page.click("#access-invite")
        expect(page.locator("#pair-form")).to_be_visible()
        page.click("#login-back")
        registration = "upgrade-required"
        page.evaluate("portalServers()")
        expect(page.locator("#access-register")).to_be_hidden()
        expect(page.locator("#access-help")).to_contain_text("обновить сервер до b14")
        registration = "open"
        page.evaluate("portalServers()")
        page.screenshot(path=str(output / "server-access.png"), full_page=True)
        page.click("#access-back")
        page.screenshot(path=str(output / "desktop.png"), full_page=True)
        page.locator("#public-servers button").first.click()
        page.click("#access-register")
        expect(page.locator("#captcha-signup-status")).to_have_text(
            "Проверка пройдена. Можно отправить форму."
        )
        page.fill("#signup-username", "qauser")
        page.fill("#signup-password", "synthetic-password")
        page.fill("#signup-repeat", "synthetic-password")
        page.click("#signup-submit")
        page.locator("#login").wait_for(state="visible")
        assert received[0]["captcha_token"] == "isolated-test-token"
        expect(page.locator("#captcha-login-status")).to_have_text(
            "Проверка пройдена. Можно отправить форму."
        )
        page.screenshot(path=str(output / "login-test-widget.png"), full_page=True)
        page.click("#login-back")
        expect(page.locator("#server-access")).to_be_visible()
        page.click("#access-back")
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=str(output / "mobile.png"), full_page=True)
        page.locator("#public-servers button").first.click()
        page.click("#access-login")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(page.locator("#login-server")).to_contain_text("Тестовый сервер QA")
        page.fill("#password", "synthetic-password")
        page.click("#login-button")
        expect(page.locator("#workspace")).to_be_visible()
        expect(page.locator("#server-access")).to_be_hidden()
        expect(page.locator("#space-name")).to_have_text("Мои файлы")
        assert received[-1]["captcha_token"] == "isolated-test-token"
        assert errors == [], errors
        browser.close()
        print(
            json.dumps(
                {
                    "browser": "passed",
                    "signup_token_sent": True,
                    "javascript_errors": errors,
                    "viewports": ["1440x1050", "390x844"],
                }
            )
        )
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
