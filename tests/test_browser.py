import hashlib
import socket
import threading
import time

import uvicorn
from playwright.sync_api import expect, sync_playwright
from test_storage import PASSWORD, Mailbox

from fresh_storage.app import create_app
from fresh_storage.settings import Settings


def test_real_browser_two_users_and_recipient(tmp_path):
    mailbox = Mailbox()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
    app = create_app(
        Settings(tmp_path / "storage", public_url=origin, minimum_free_bytes=0), mailbox
    )
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "Test server did not start"
        time.sleep(0.02)
    errors = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path="C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
                headless=True,
            )
            alice, bob, recipient = (browser.new_context(accept_downloads=True) for _ in range(3))

            def register(context, email):
                page = context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(origin)
                page.get_by_role("button", name="Создать аккаунт", exact=True).click()
                page.locator("#email").fill(email)
                page.get_by_role("button", name="Получить письмо", exact=True).click()
                expect(page.locator("#notice")).to_contain_text("Проверьте почту")
                page.goto(mailbox.messages[-1][2])
                page.locator("#new-password").fill(PASSWORD)
                page.get_by_role("button", name="Сохранить пароль", exact=True).click()
                expect(page.locator("#drive")).to_be_visible()
                expect(page.locator("#identity")).to_have_text(email)
                return page

            a = register(alice, "alice@example.com")
            b = register(bob, "bob@example.com")
            # Larger than a single 8 MiB request, with a browser-side SHA-256.
            payload = bytes(range(256)) * (17 * 4096)
            source = tmp_path / "large.bin"
            source.write_bytes(payload)
            a.locator("#file-input").set_input_files(source)
            expect(a.locator("#entries .row")).to_have_count(1, timeout=60000)
            entry = a.locator("#entries .row").get_attribute("data-id")
            with a.expect_download() as downloaded:
                a.get_by_role("link", name="Скачать", exact=True).click()
            with open(downloaded.value.path(), "rb") as stream:
                assert (
                    hashlib.file_digest(stream, "sha256").digest()
                    == hashlib.sha256(payload).digest()
                )
            # Real cookies for Bob must not grant access to Alice's direct file URL.
            assert bob.request.get(origin + f"/api/files/{entry}/content").status == 404
            expect(b.locator("#entries")).to_contain_text("Здесь пока пусто")

            a.locator("#file-input").set_input_files(
                {"name": "note.txt", "mimeType": "text/plain", "buffer": b"Private cloud preview"}
            )
            expect(a.locator("#entries .row")).to_have_count(2)
            a.get_by_role("button", name="↗ note.txt", exact=True).click()
            expect(a.locator("#preview")).to_be_visible()
            expect(a.frame_locator("#preview-frame").locator("body")).to_contain_text(
                "Private cloud preview"
            )
            a.get_by_role("button", name="Закрыть", exact=True).first.click()
            row = a.locator(".row").filter(
                has=a.get_by_role("button", name="↗ note.txt", exact=True)
            )
            row.get_by_role("button", name="Поделиться", exact=True).click()
            a.get_by_role("button", name="Создать ссылку", exact=True).click()
            expect(a.locator("#share-url")).not_to_have_value("")
            link = a.locator("#share-url").input_value()
            public = recipient.new_page()
            public.goto(link)
            expect(public.locator("#public-name")).to_have_text("note.txt")
            with public.expect_download() as download:
                public.get_by_role("link", name="Скачать", exact=True).click()
            assert download.value.path().read_bytes() == b"Private cloud preview"
            a.locator("#close-share").click()
            a.locator("#links-tab").click()
            a.get_by_role("button", name="Отключить", exact=True).click()
            public.reload()
            expect(public.locator("#notice")).to_contain_text("Ссылка истекла или отключена")

            # An interrupted upload persists; reselecting its source continues at the saved offset.
            resumable = tmp_path / "resumed.txt"
            resumable.write_bytes(b"Resumed through browser")
            sha = hashlib.sha256(resumable.read_bytes()).hexdigest()
            csrf = alice.request.get(origin + "/api/me").json()["csrf"]
            headers = {"X-CSRF-Token": csrf}
            item = alice.request.post(
                origin + "/api/uploads",
                data={"name": resumable.name, "size": resumable.stat().st_size, "sha256": sha},
                headers=headers,
            ).json()
            assert alice.request.put(
                origin + "/api/uploads/" + item["id"],
                data=resumable.read_bytes()[:7],
                headers={**headers, "Upload-Offset": "0"},
            ).ok
            a.reload()
            expect(a.locator("#jobs")).to_contain_text("Незавершённая загрузка")
            with a.expect_file_chooser() as chooser:
                a.get_by_role("button", name="Выбрать исходный файл", exact=True).click()
            chooser.value.set_files(resumable)
            expect(a.locator("#entries .row")).to_have_count(3)
            a.locator("#file-input").set_input_files(
                {"name": "empty.txt", "mimeType": "text/plain", "buffer": b""}
            )
            expect(a.locator("#entries .row")).to_have_count(4)
            # Remembered session survives reload; responsive layout is also usable.
            a.set_viewport_size({"width": 390, "height": 844})
            a.reload()
            expect(a.locator("#identity")).to_have_text("alice@example.com")
            assert a.evaluate("document.documentElement.scrollWidth <= innerWidth")
            a.set_viewport_size({"width": 1280, "height": 900})
            # Lost create acknowledgement: use the already-created upload, not a duplicate.
            dropped = [False]

            def drop_created(route):
                if route.request.method == "POST" and not dropped[0]:
                    dropped[0] = True
                    route.fetch()
                    route.abort("failed")
                else:
                    route.continue_()

            a.route("**/api/uploads", drop_created)
            a.locator("#file-input").set_input_files(
                {
                    "name": "lost-create.txt",
                    "mimeType": "text/plain",
                    "buffer": b"Recovered acknowledgement",
                }
            )
            expect(a.locator("#entries .row")).to_have_count(5)
            assert dropped[0]
            a.unroute("**/api/uploads", drop_created)

            # Lost completion acknowledgement: retry must not publish the same file twice.
            finished = [False]

            def drop_completed(route):
                if not finished[0]:
                    finished[0] = True
                    route.fetch()
                    route.abort("failed")
                else:
                    route.continue_()

            a.route("**/api/uploads/*/complete", drop_completed)
            a.locator("#file-input").set_input_files(
                {
                    "name": "lost-complete.txt",
                    "mimeType": "text/plain",
                    "buffer": b"Only one published copy",
                }
            )
            expect(a.locator("#jobs")).to_contain_text("Загрузка остановлена")
            a.get_by_role("button", name="Продолжить", exact=True).click()
            expect(a.locator("#entries .row")).to_have_count(6)
            assert finished[0]
            a.unroute("**/api/uploads/*/complete", drop_completed)

            # Revoked sessions bring the login form back and clear private UI state.
            with app.state.db.transaction() as connection:
                connection.execute(
                    "DELETE FROM sessions WHERE user IN (SELECT id FROM users WHERE email='alice@example.com')"
                )
            a.locator("#files-tab").click()
            expect(a.locator("#welcome")).to_be_visible()
            expect(a.locator("#identity")).to_have_text("")
            a.locator("#email").fill("bob@example.com")
            a.locator("#password").fill(PASSWORD)
            a.get_by_role("button", name="Войти", exact=True).click()
            expect(a.locator("#identity")).to_have_text("bob@example.com")
            expect(a.locator("#entries")).to_contain_text("Здесь пока пусто")
            assert not errors, errors
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
