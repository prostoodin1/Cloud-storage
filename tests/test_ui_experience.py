import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from cloud_storage.client.settings import ClientSettingsStore
from cloud_storage.client.window import ClientWindow
from cloud_storage.ui.experience import LivingSurface, ServerOverview, motion_allowed


def test_storage_failure_is_separate_from_server_access():
    _app = QApplication.instance() or QApplication([])
    overview = ServerOverview()
    overview.update_state(
        "Home",
        {"status": "ok"},
        {"ready": False, "roots": [{"reason": "storage_capacity"}]},
        {"enabled": True, "connection": {"configured": True}},
    )
    assert "прежнее" in overview.network.text()
    assert "освободите место" in overview.storage.text()
    assert overview.files.isEnabled() and overview.invite.isEnabled()
    overview.update_state("Home", None, {}, {"enabled": True})
    assert not overview.files.isEnabled() and not overview.invite.isEnabled()
    overview.close()


def test_reduced_motion_never_starts_background_timer(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("CS_REDUCE_MOTION", "1")
    surface = LivingSurface()
    surface.show()
    app.processEvents()
    assert not motion_allowed() and not surface.timer.isActive()
    surface.hide()
    assert not surface.permission_timer.isActive()
    surface.close()


def test_native_login_does_not_start_twice_and_recovers_after_failure(tmp_path, monkeypatch):
    _app = QApplication.instance() or QApplication([])
    window = ClientWindow(ClientSettingsStore(tmp_path), smoke_test=True)
    queued = []
    monkeypatch.setattr(window, "_start_task", lambda *args, **kwargs: queued.append(args))
    try:
        window.login_identity()
        window.login_identity()
        assert len(queued) == 1
        assert not window.server_select_button.isEnabled()
        window._identity_login_failed("test connection failure")
        assert window.server_select_button.isEnabled()
        window.login_identity()
        assert len(queued) == 2
    finally:
        window.close()
