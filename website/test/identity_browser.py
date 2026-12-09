"""Real browser + real identity HTTP service; isolated fake mail and CAPTCHA.

No production email, no real CAPTCHA solving, no production accounts or files.
"""

import hashlib
import socket
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import uvicorn
from playwright.sync_api import expect, sync_playwright

from cloud_storage.identity.app import IdentityConfig, create_app
from cloud_storage.identity.crypto import totp
from cloud_storage.identity.store import digest, now


def main():
    mail = []
    output = Path(__file__).resolve().parents[4] / "work/identity-preview"
    output.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cloud-identity-browser-") as folder:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        origin = "http://127.0.0.1:" + str(sock.getsockname()[1])
        app = create_app(
            IdentityConfig(
                Path(folder),
                origin,
                frozenset({"browser@example.com"}),
                lambda *args: mail.append(args),
                lambda value, ip, action: value == "isolated-browser-token",
                "isolated-browser-key",
            )
        )
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False))
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.01)
        try:
            with sync_playwright() as runtime:
                browser = runtime.chromium.launch(
                    executable_path="C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
                    headless=True,
                )
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.route(
                    "https://challenges.cloudflare.com/**",
                    lambda route: route.fulfill(
                        content_type="text/javascript",
                        body="window.turnstile={render:(selector,options)=>{document.querySelector(selector).textContent='Изолированная проверка теста';options.callback('isolated-browser-token');return 1;},remove:()=>{},reset:()=>{}};",
                    ),
                )
                page.goto(origin + "/account/")
                page.click("#show-register")
                page.fill("#email", "browser@example.com")
                page.fill("#name", "Тестовый владелец")
                page.fill("#password", "browser-password-private-test")
                page.click("#submit")
                expect(page.locator("#status")).to_contain_text("письмо")
                assert len(mail) == 1
                page.goto(mail[0][2])
                expect(page.locator("#servers")).to_be_visible()
                expect(page.locator("#server-list")).to_contain_text("пока нет серверов")
                page.screenshot(path=str(output / "desktop.png"), full_page=True)
                page.click("#settings")
                page.fill("#mfa-password", "browser-password-private-test")
                page.click("#setup-mfa")
                expect(page.locator("#mfa-secret")).not_to_have_text("")
                secret = page.locator("#mfa-secret").inner_text()
                page.fill("#mfa-code", totp(secret, now() // 30))
                page.click("#mfa-form button")
                expect(page.locator("#recovery-codes")).to_contain_text("Сохраните коды")
                # UI gateway fixture uses the actual Core response shape; signed
                # authorization and filesystem bytes are tested in test_identity.
                with app.state.store.db() as db:
                    uid = db.execute("SELECT id FROM accounts").fetchone()[0]
                    db.execute(
                        "INSERT INTO servers VALUES(?,?,?,?,?,?,1,1)",
                        (
                            "fixture-server",
                            uid,
                            "Тестовое хранилище",
                            "https://storage.example",
                            digest("fixture-secret"),
                            now(),
                        ),
                    )
                    db.execute(
                        "INSERT INTO members VALUES(?,?,?,?,1,0)",
                        ("fixture-server", uid, 3 * 1024**3, "write"),
                    )
                entries = [{"name": "Documents", "type": "directory"}]
                received = []

                def storage(route):
                    url = urlsplit(route.request.url)
                    path = url.path.split("/v2/storage/fixture-server/")[-1]
                    method = route.request.method
                    body = {}
                    if path == "spaces":
                        body = [
                            {
                                "id": "personal",
                                "name": "Мои файлы",
                                "quota_bytes": 3 * 1024**3,
                                "used_bytes": 64,
                                "can_upload": True,
                                "can_modify": True,
                                "can_delete": True,
                            }
                        ]
                    elif path.endswith("/entries"):
                        directory = parse_qs(url.query).get("directory", [""])[0]
                        body = entries if not directory else []
                    elif path.endswith("/directories"):
                        payload = route.request.post_data_json
                        assert payload["logical_path"] == "NewFolder"
                        entries.append({"name": "NewFolder", "type": "directory"})
                    elif path.endswith("/uploads"):
                        payload = route.request.post_data_json
                        received.append(payload)
                        body = {
                            "id": "fixture-upload",
                            "received_bytes": 0,
                            "max_chunk_bytes": 8388608,
                        }
                    elif path == "uploads/fixture-upload" and method == "PATCH":
                        body = {"received_bytes": 64}
                    elif path == "uploads/fixture-upload/complete":
                        entries.append({"name": "sample.bin", "type": "file"})
                        body = {"sha256": hashlib.sha256(b"a" * 64).hexdigest()}
                    elif path.endswith("/moves"):
                        payload = route.request.post_data_json
                        assert payload["source_path"] == "sample.bin"
                        next(row for row in entries if row["name"] == "sample.bin")["name"] = (
                            payload["destination_path"]
                        )
                    elif path.endswith("/files/renamed.bin") and method == "DELETE":
                        entries[:] = [row for row in entries if row["name"] != "renamed.bin"]
                    else:
                        raise AssertionError((method, path))
                    route.fulfill(json=body)

                page.route(origin + "/v2/storage/fixture-server/**", storage)
                page.click("#home")
                page.get_by_role("button", name="Открыть файлы", exact=True).click()
                page.locator("#entries").get_by_role("button", name="Открыть", exact=True).click()
                expect(page.locator("#path")).to_have_text("/Documents")
                page.click("#up")
                page.once("dialog", lambda dialog: dialog.accept("NewFolder"))
                page.click("#new-folder")
                expect(page.locator("#entries")).to_contain_text("NewFolder")
                file = Path(folder) / "sample.bin"
                file.write_bytes(b"a" * 64)
                page.locator("#upload").set_input_files(file)
                expect(page.locator("#entries")).to_contain_text("sample.bin")
                assert received[0]["size_bytes"] == 64
                assert received[0]["sha256"] == hashlib.sha256(b"a" * 64).hexdigest()
                row = page.locator("#entries>div").filter(has_text="sample.bin")
                page.once("dialog", lambda dialog: dialog.accept("renamed.bin"))
                row.get_by_role("button", name="Переименовать").click()
                expect(page.locator("#entries")).to_contain_text("renamed.bin")
                row = page.locator("#entries>div").filter(has_text="renamed.bin")
                page.once("dialog", lambda dialog: dialog.accept())
                row.get_by_role("button", name="Удалить").click()
                expect(page.locator("#entries")).not_to_contain_text("renamed.bin")
                page.screenshot(path=str(output / "files.png"), full_page=True)
                page.click("#home")
                page.set_viewport_size({"width": 390, "height": 844})
                page.screenshot(path=str(output / "mobile.png"), full_page=True)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.goto(origin + "/account/#view=members&server=fixture-server")
                expect(page.locator("#members")).to_be_visible()
                expect(page.locator("#members-title")).to_contain_text("участники")
                assert not errors, errors
                browser.close()
                print(
                    "Passed: real HTTP registration, confirmation, automatic browser session, dashboard, MFA, desktop/mobile layouts. Mail/CAPTCHA isolated; no JS errors."
                )
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()


if __name__ == "__main__":
    main()
