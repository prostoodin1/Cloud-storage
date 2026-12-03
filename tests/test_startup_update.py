from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from cloud_storage.ui.startup_update import StartupUpdate
from cloud_storage.ui.startup_update import check_before_start
from cloud_storage.updates import UpdateInfo, UpdatePackage, UpdatePreferences


def update_info(version="99.0.0"):
    return UpdateInfo("client", version, "stable", "", "Test",
                      UpdatePackage("https://example.com/setup.exe", "a" * 64, 3, "setup.exe"))


@pytest.fixture
def gate():
    app = QApplication.instance() or QApplication([])
    events = []
    service = SimpleNamespace(
        load_preferences=lambda: UpdatePreferences(policy="install", channel="stable"),
        launch_installer=lambda *args: events.append("install"),
    )
    dialog = StartupUpdate(service)
    yield dialog, events
    dialog.reject()
    dialog.deleteLater()


def test_current_and_older_versions_do_not_download(gate):
    dialog, events = gate
    dialog.run_task = lambda *args: pytest.fail("must not download an older release")
    dialog.checked([update_info("0.1.0")])
    assert not events
    assert not dialog.installing


def test_verified_download_launches_installer_before_workspace(gate, tmp_path):
    dialog, events = gate
    dialog.downloaded(update_info(), tmp_path / "setup.exe")
    assert events == ["install"]
    assert dialog.installing


def test_rejected_dialog_ignores_late_worker_result(gate, monkeypatch):
    dialog, events = gate
    queued = []
    pool = SimpleNamespace(start=lambda task: queued.append(task))
    monkeypatch.setattr("cloud_storage.ui.startup_update.QThreadPool.globalInstance", lambda: pool)
    dialog.run_task(lambda: "package", lambda value: events.append(value))
    dialog.reject()
    assert dialog.skipped
    queued[0].signals.success.emit("package")
    assert not dialog.tasks
    dialog.failed("offline")
    assert "offline" not in dialog.status.text()
    assert not events


def test_failed_installer_keeps_workspace_available(gate, tmp_path):
    dialog, events = gate
    def reject(*args):
        raise OSError("UAC cancelled")
    dialog.service.launch_installer = reject
    dialog.downloaded(update_info(), tmp_path / "setup.exe")
    assert not dialog.installing
    assert "UAC cancelled" in dialog.status.text()


def test_current_release_finishes_real_startup_dialog(gate, monkeypatch):
    dialog, _ = gate
    dialog.reject()
    monkeypatch.setattr("cloud_storage.ui.startup_update.is_frozen_windows", lambda: True)
    dialog.service.list_versions = lambda channel: [update_info("0.1.0")]
    assert check_before_start(dialog.service)
