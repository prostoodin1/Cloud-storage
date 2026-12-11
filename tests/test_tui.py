import asyncio
import threading
import time

from textual.widgets import Button, DataTable, Input, Static, TabbedContent, TextArea

from fresh_storage.manager import ServerController, create_profile
from fresh_storage.tui import ServerPanel, Setup, attention_reasons, free_port


def test_offline_interface_smoke_covers_tabs_and_setup(capsys):
    import json

    from fresh_storage.tui import verify_interface

    verify_interface()
    result = json.loads(capsys.readouterr().out)
    assert result["interface"] == "ok" and result["tabs"] == 5
    assert result["setup"] and result["network_used"] is False


async def wait_state(app, pilot, expected):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if app.snapshot_value["state"] == expected:
            return
        await pilot.pause(0.1)
    raise AssertionError(str(app.query_one("#notice", Static).render()))


def test_setup_modal_keyboard_tabs_and_resize(tmp_path):
    config = tmp_path / "server.json"

    async def scenario():
        app = ServerPanel(config)
        async with app.run_test(size=(120, 42)) as pilot:
            assert app.snapshot_value["state"] == "unconfigured"
            assert app.query_one("#start", Button).disabled
            await pilot.press("2")
            assert app.query_one("#tabs", TabbedContent).active == "storage"
            await pilot.press("3")
            assert app.query_one("#tabs", TabbedContent).active == "access"
            await pilot.press("4")
            assert app.query_one("#tabs", TabbedContent).active == "journal"
            await pilot.press("1")
            await pilot.click("#setup")
            await pilot.pause()
            assert isinstance(app.screen, Setup)
            app.screen.query_one("#setup-name", Input).value = "My server"
            app.screen.query_one("#setup-state", Input).value = str(tmp_path / "accounts")
            app.screen.query_one("#setup-roots", TextArea).load_text(
                str(tmp_path / "drive-one") + "\n" + str(tmp_path / "drive-two")
            )
            await app.refresh_status()  # A modal must not break periodic background refresh.
            await pilot.click("#setup-save")
            await pilot.pause()
            await app.refresh_status()
            assert config.exists()
            await wait_state(app, pilot, "stopped")
            assert app.snapshot_value["state"] == "stopped"
            assert len(app.snapshot_value["volumes"]) == 2
            assert not app.query_one("#start", Button).disabled
            await pilot.resize_terminal(80, 24)
            await pilot.pause()
            assert app.query_one("#state", Static).is_mounted
            await pilot.press("q")

    asyncio.run(scenario())


def test_panel_closure_keeps_real_background_server_alive(tmp_path, monkeypatch):
    config = tmp_path / "server.json"
    port = free_port()
    create_profile(
        config,
        "Test panel",
        tmp_path / "state",
        [tmp_path / "disk"],
        port,
        f"http://127.0.0.1:{port}",
    )
    for name, value in {
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": "9",
        "SMTP_FROM": "test@example.com",
        "SMTP_USER": "test",
        "SMTP_PASSWORD": "unused-fixture",
    }.items():
        monkeypatch.setenv(name, value)
    controller = ServerController(config)

    async def scenario():
        app = ServerPanel(config)
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.click("#start")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await wait_state(app, pilot, "running")
            assert app.snapshot_value["state"] == "running"
            assert not app.query_one("#stop", Button).disabled
            assert app.query_one("#save-access", Button).disabled
            await pilot.press("q")
        assert controller.snapshot()["state"] == "running"
        # A newly opened panel reconnects instead of starting another process.
        original = controller.runtime()["pid"]
        reopened = ServerPanel(config)
        async with reopened.run_test(size=(100, 34)) as pilot:
            await pilot.pause()
            assert reopened.snapshot_value["state"] == "running"
            assert controller.runtime()["pid"] == original
            await pilot.click("#stop")
            await pilot.pause()
            await pilot.click("#no")
            await pilot.pause()
            assert controller.snapshot()["state"] == "running"

    try:
        asyncio.run(scenario())
    finally:
        if controller.runtime():
            controller.stop()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and controller.snapshot()["state"] != "stopped":
            time.sleep(0.1)
        assert controller.snapshot()["state"] == "stopped"


class PanelFixture:
    def __init__(self, config):
        self.config = config
        self.state = "running"
        self.users = [
            {"id": "a" * 32, "email": "one@example.com", "verified": 1, "enabled": 1},
            {"id": "b" * 32, "email": "two@example.com", "verified": 1, "enabled": 1},
        ]
        self.changed = []
        self.reading, self.release = threading.Event(), threading.Event()

    def snapshot(self):
        return {
            "state": self.state,
            "name": "Fixture",
            "url": "http://127.0.0.1:8800",
            "signup": True,
            "quota": None,
            "volumes": [],
            "transfers": [],
            "users": [dict(user) for user in self.users],
            "network": {"title": "Не проверен"},
        }

    def journal(self):
        return "Fixture events"

    def user_access(self, ident, enabled):
        self.changed.append((ident, enabled))

    def diagnose(self):
        self.reading.set()
        assert self.release.wait(5)

    def start(self):
        self.state = "running"


def test_attention_uses_current_conditions_not_normal_stopped_state():
    assert attention_reasons({"state": "stopped"}) == {}
    reasons = attention_reasons({
        "state": "unmanaged", "signup": True, "mail_configured": False,
        "volumes": [{"online": False, "free": 0, "total": 0}],
        "public_tunnel": {"status": "disconnected", "detail": "Нет связи со шлюзом"},
    })
    assert set(reasons) == {"home", "storage", "access", "zrok"}
    assert "storage" in attention_reasons({
        "volumes": [{"online": True, "free": 4, "total": 100}]
    })
    assert attention_reasons({
        "volumes": [{"online": True, "free": 5, "total": 100}]
    }) == {}


def test_badges_clear_after_recovery_and_spinner_tracks_work(tmp_path):
    fixture = PanelFixture(tmp_path / "server.json")

    async def scenario():
        app = ServerPanel(fixture.config, controller=fixture)
        async with app.run_test(size=(120, 45)) as pilot:
            tabs = app.query_one("#tabs", TabbedContent)
            fixture.state = "unmanaged"
            await app.refresh_status()
            assert "!" in str(tabs.get_tab("home").label)
            assert tabs.get_tab("home").tooltip
            fixture.state = "running"
            await app.refresh_status()
            assert "!" not in str(tabs.get_tab("home").label)
            assert not app.query_one("#attention", Static).display
            app.perform(lambda: (_ for _ in ()).throw(RuntimeError("Test failure")), "OK")
            assert app.query_one("#activity").display
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not app.query_one("#activity").display
            assert "!" in str(tabs.get_tab("journal").label)
            app.perform(lambda: None, "Готово")
            await app.workers.wait_for_complete()
            assert "!" not in str(tabs.get_tab("journal").label)

    asyncio.run(scenario())


def test_selected_account_does_not_change_during_confirmation(tmp_path):
    fixture = PanelFixture(tmp_path / "server.json")

    async def scenario():
        app = ServerPanel(fixture.config, controller=fixture)
        async with app.run_test(size=(120, 45)) as pilot:
            app.action_tab("access")
            await pilot.pause()
            app.query_one("#users", DataTable).move_cursor(row=1)
            app.query_one("#user-access", Button).focus()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            fixture.users.insert(
                0, {"id": "c" * 32, "email": "new@example.com", "verified": 1, "enabled": 1}
            )
            await app.refresh_status()
            await pilot.click("#yes")
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert fixture.changed == [("b" * 32, False)]

    asyncio.run(scenario())


def test_network_check_does_not_disable_server_controls(tmp_path):
    fixture = PanelFixture(tmp_path / "server.json")
    fixture.state = "stopped"

    async def scenario():
        app = ServerPanel(fixture.config, controller=fixture)
        async with app.run_test(size=(120, 42)) as pilot:
            app.action_tab("access")
            await pilot.pause()
            await pilot.click("#diagnose")
            assert await asyncio.to_thread(fixture.reading.wait, 3)
            app.action_tab("home")
            await pilot.pause()
            await app.refresh_status()
            assert not app.query_one("#start", Button).disabled
            fixture.release.set()
            await app.workers.wait_for_complete()

    try:
        asyncio.run(scenario())
    finally:
        fixture.release.set()
