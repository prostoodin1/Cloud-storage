import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QScrollArea, QTabWidget

from cloud_storage.container_manager.window import ContainerManagerWindow
from cloud_storage.models import AppSettings, DiskConfiguration, DiskRole, DiskSnapshot
from cloud_storage.pairing import build_connection_code
from cloud_storage.services.core_client import (
    CoreApiError,
    CoreClient,
    CoreSupervisor,
    CoreUnavailable,
)
from cloud_storage.services.settings_store import SettingsStore
from cloud_storage.ui.connection_page import ConnectionCodePanel
from cloud_storage.ui.dialogs import DiskDetailDialog
from cloud_storage.ui.main_window import MainWindow


@pytest.fixture(autouse=True)
def isolate_server_startup(monkeypatch):
    monkeypatch.setattr(CoreSupervisor, "ensure_available", lambda self: None)


class FakeDiskService:
    def discover(self):
        return [
            DiskSnapshot(
                id="disk-test",
                mountpoint="X:\\",
                device="fake",
                label="Test disk",
                filesystem="NTFS",
                total_bytes=100 * 1024**3,
                used_bytes=25 * 1024**3,
                free_bytes=75 * 1024**3,
            )
        ]


def test_dashboard_reports_blocked_uploads_even_when_core_is_running():
    from cloud_storage.ui.pages import DashboardPage

    app = QApplication.instance() or QApplication([])
    page = DashboardPage()
    page.set_storage_readiness({"ready": False, "roots": [{
        "reason": "storage_capacity", "path": "C:/storage", "free_bytes": 20 * 1024**3,
        "used_percent": 98, "max_fill_percent": 90,
    }]}, online=True)
    text = page.storage_readiness_label.text()
    assert "Загрузка файлов сейчас недоступна" in text
    assert "98%" in text and "90%" in text
    page.set_storage_readiness({"ready": False, "roots": [{
        "reason": "storage_unavailable", "path": "D:/CloudStorageData",
    }]}, online=True)
    assert "D:/CloudStorageData" in page.storage_readiness_label.text()
    assert "подключение и питание" in page.storage_readiness_label.text()
    page.set_storage_readiness({"ready": True, "roots": []}, online=True)
    assert "готово к записи" in page.storage_readiness_label.text()
    page.close()
    app.processEvents()


class FakeContainerClient:
    def control_center(self):
        return {
            "sandbox": {
                "available": True,
                "runtime": "docker",
                "automatic_max": {"cpu": 4, "memory_mib": 4096},
            },
            "cells": [
                {
                    "id": "cell-1",
                    "name": "Bot box",
                    "image": "python:3.12-alpine",
                    "command": ["python", "-c", "print('ok')"],
                    "cpu_limit": 1.0,
                    "memory_mib": 256,
                    "storage_mib": 512,
                    "timeout_seconds": 300,
                    "network_enabled": False,
                    "status": "ready",
                    "last_result": "",
                }
            ],
        }


def test_main_window_smoke(tmp_path) -> None:
    app = QApplication.instance() or QApplication([])
    window = MainWindow(store=SettingsStore(tmp_path), disk_service=FakeDiskService())
    window.refresh_disks()
    app.processEvents()

    assert [button.text() for button in window._primary_navigation.values()] == ['Обзор','Хранилище','Участники','Настройки']
    assert window.network_share_page not in window._primary_navigation
    assert window.connection_page.panel is not None
    assert window.settings_page.connection_panel is not None
    assert window.transfers_page.direction == "all"
    assert window.help_page.article_list.count() > 0
    assert window.settings_page.lan_port.value() == 8766
    assert window.settings_page.remote_port.value() == 8767
    assert window.settings_page.remote_enabled.isChecked() is False
    assert window.settings_page.remote_status_label is not None
    assert window.settings_page.remote_audit_rows is not None
    assert window.settings_page.zrok_port.value() == 8769
    assert window.settings_page.zrok_enabled.isChecked() is False
    assert window.settings_page.zrok_executable.text() == "cloudflared"
    assert window.settings_page.zrok_status_label is not None
    assert window.settings_page.zrok_restart_button is not None
    assert window.settings_page.support_bundle_button is not None
    assert window.settings_page.automation_create_button is None
    assert window.settings_page.automation_trigger is None
    assert window.settings_page.notification_rows is not None
    assert window.settings_page.integration_rows is not None
    assert len(window.disks) == 1
    assert window.disks[0].label == "Test disk"

    window.close()


def test_startup_opens_dashboard_even_when_server_does_not_answer(tmp_path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(CoreClient, "try_health", lambda self, timeout=0.4: None)
    window = MainWindow(store=SettingsStore(tmp_path), disk_service=FakeDiskService())
    try:
        assert window.screens.currentWidget() is window.launcher
        app.processEvents()
        assert QThreadPool.globalInstance().waitForDone(5000)
        app.processEvents()
        assert window.screens.currentWidget() is window.workspace
        assert window.stack.currentWidget() is window.overview_page
        assert "пока недоступно" in window.statusBar().currentMessage()
        assert window.disks[0].label == "Test disk"

        disks = window.navigation_menu.actions()[2]
        disks.trigger()
        assert window.screens.currentWidget() is window.workspace
        assert window.stack.currentWidget() is window.disks_page
        assert "Диски" in window.quick_navigation.accessibleDescription()
        window.navigation_menu.actions()[8].trigger()
        assert window.stack.currentWidget() is window.network_share_page
        share_page = window.network_share_page
        share_page.host.setText("192.0.2.10")
        share_page.share.clear()
        share_page.share.addItem("Camera Clips")
        assert share_page.windows_address.text() == r"\\192.0.2.10\Camera Clips"
        assert share_page.smb_address.text() == "smb://192.0.2.10/Camera%20Clips"
        app.processEvents()
    finally:
        window.close()


def test_connection_panel_generates_without_manual_ip() -> None:
    app = QApplication.instance() or QApplication([])
    panel = ConnectionCodePanel()
    panel.set_data(
        {
            "lan": {
                "enabled": True,
                "endpoints": ["https://192.168.1.20:8766"],
                "fingerprint": "ab" * 32,
            }
        },
        [{"id": "user-1", "username": "alex", "display_name": "Alex"}],
        {},
    )
    panel.scope.setCurrentIndex(panel.scope.findData("lan"))
    app.processEvents()
    spy = QSignalSpy(panel.generation_requested)

    assert panel.layout().indexOf(panel.dynamic_card) < panel.layout().indexOf(panel.users_toggle)
    assert panel.users_container.isVisibleTo(panel)
    panel.users_toggle.click()
    assert not panel.users_container.isVisible()
    panel.users_toggle.click()

    panel.generate_button.click()

    assert panel.endpoint.text() == "https://192.168.1.20:8766"
    assert spy.count() == 1
    assert list(spy.at(0)) == ["user-1", "alex", "lan"]

    panel.show_code(
        build_connection_code(
            "ABCD-2345",
            "https://192.168.1.20:8766",
            "ab" * 32,
            "alex",
        ),
        "Готово",
    )
    assert panel.generated_username.text() == "alex"
    assert "username=alex" in panel.invitation_link.text()
    assert panel.qr_label.pixmap() is not None


def test_disk_role_survives_a_changed_windows_disk_id(tmp_path) -> None:
    app = QApplication.instance() or QApplication([])
    store = SettingsStore(tmp_path)
    settings = AppSettings()
    settings.disk_configurations["old-transient-id"] = DiskConfiguration(
        role=DiskRole.CACHE,
        identity_mountpoint="X:\\",
        identity_device="fake",
    )
    settings.known_disk_ids.append("old-transient-id")
    store.save(settings)

    window = MainWindow(store=store, disk_service=FakeDiskService())
    app.processEvents()
    assert QThreadPool.globalInstance().waitForDone(5000)
    app.processEvents()

    restored = store.load()
    assert "old-transient-id" not in restored.disk_configurations
    assert restored.disk_configurations["disk-test"].role == DiskRole.CACHE
    assert restored.disk_configurations["disk-test"].identity_mountpoint == "X:\\"
    window.close()


def test_separate_container_manager_renders_resource_boxes() -> None:
    app = QApplication.instance() or QApplication([])
    window = ContainerManagerWindow(client=FakeContainerClient())
    QThreadPool.globalInstance().waitForDone(1000)
    app.processEvents()

    assert window.cell_list.count() == 1
    assert "Bot box" in window.cell_list.item(0).text()
    assert "docker" in window.runtime_status.text()
    window.close()


def test_advanced_mode_is_saved_immediately_and_survives_refresh(tmp_path) -> None:
    app = QApplication.instance() or QApplication([])
    store = SettingsStore(tmp_path)
    window = MainWindow(store=store, disk_service=FakeDiskService())

    window.settings_page.mode.setCurrentIndex(1)
    app.processEvents()

    assert window.settings.advanced_mode is True
    assert store.load().advanced_mode is True

    window.refresh_disks()
    app.processEvents()

    assert window.settings_page.mode.currentData() is True
    window.close()


def test_every_settings_section_is_scrollable_and_has_explanatory_text(tmp_path) -> None:
    app = QApplication.instance() or QApplication([])
    window = MainWindow(store=SettingsStore(tmp_path), disk_service=FakeDiskService())
    page = window.settings_page
    page.mode.setCurrentIndex(1)
    window.resize(1040, 700)
    window.show()
    app.processEvents()

    assert page.section_list.count() == len(page._SECTIONS)
    for row in range(page.section_list.count()):
        page.section_list.setCurrentRow(row)
        app.processEvents()
        section = page.stack.currentWidget()
        assert isinstance(section, QScrollArea)
        assert section.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
        text = " ".join(
            label.text().strip() for label in section.findChildren(QLabel) if label.text().strip()
        )
        assert len(text) > 40, page.section_list.currentItem().text()
        assert "станет активным" not in text

    window.close()


def test_system_tabs_work_offline_and_settings_links_open_requested_tab(tmp_path) -> None:
    app = QApplication.instance() or QApplication([])
    window = MainWindow(store=SettingsStore(tmp_path), disk_service=FakeDiskService())
    page = window.control_page

    page.update_data({}, online=False)
    page.open_tab("docker")
    app.processEvents()

    assert page.isEnabled() is True
    assert page.tabs.isEnabled() is True
    assert page.tabs.tabText(page.tabs.currentIndex()) == "Система"

    window.settings_page.system_section_requested.emit("ssh")
    app.processEvents()
    assert window.stack.currentWidget() is page
    assert page.tabs.tabText(page.tabs.currentIndex()) == "Система"
    window.close()


def test_save_button_only_appears_after_real_settings_change(tmp_path) -> None:
    app = QApplication.instance() or QApplication([])
    window = MainWindow(store=SettingsStore(tmp_path), disk_service=FakeDiskService())
    page = window.settings_page
    app.processEvents()

    assert page.save_button.isHidden()
    page.server_name.setText("Изменённое имя")
    app.processEvents()
    assert not page.save_button.isHidden()

    page.load_settings(window.settings, str(window.store.path))
    app.processEvents()
    assert page.save_button.isHidden()
    window.close()


def test_all_manager_routes_and_nested_tabs_render(tmp_path) -> None:
    app = QApplication.instance() or QApplication([])
    window = MainWindow(store=SettingsStore(tmp_path), disk_service=FakeDiskService(), smoke_test=True)
    window.resize(1040, 700)
    window.show()

    def visit_tabs(widget):
        labels = []
        for tabs in widget.findChildren(QTabWidget):
            if not tabs.isVisible():
                continue
            for index in range(tabs.count()):
                tabs.setCurrentIndex(index)
                app.processEvents()
                assert tabs.currentWidget().isVisible()
                assert tabs.currentWidget().width() > 0
                labels.append(tabs.tabText(index))
        return labels

    visited = []
    try:
        for action, page in zip(window._nav_actions, window._nav_pages, strict=True):
            action.trigger()
            app.processEvents()
            assert window.stack.currentWidget() is page
            assert page.isVisible()
            visited.extend(visit_tabs(page))
        assert len(window._nav_pages) == 9

        settings = window.settings_page
        window._show_page(settings)
        settings.show_section("Хранилище")
        for button in settings.stack.currentWidget().findChildren(QPushButton):
            if "резервным копиям" in button.text().casefold() or "резервные копии" in button.text().casefold():
                button.click()
                break
        assert settings.section_list.currentItem().text() == "Резервные копии"
        window.control_page.open_network_settings_requested.emit()
        assert settings.section_list.currentItem().text() == "Сеть"
        assert settings.mode.currentData() is True
        for row in range(settings.section_list.count()):
            settings.section_list.setCurrentRow(row)
            app.processEvents()
            assert settings.stack.currentWidget().isVisible()
            visited.extend(visit_tabs(settings.stack.currentWidget()))
        assert settings.section_list.count() == 19
        dialog = DiskDetailDialog(FakeDiskService().discover()[0], DiskConfiguration())
        dialog.show()
        app.processEvents()
        visited.extend(visit_tabs(dialog))
        assert len(visited) == 10, visited
        dialog.close()
    finally:
        window.close()


def test_refresh_preserves_unsaved_fields_and_isolates_failed_endpoint(tmp_path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    window = MainWindow(store=SettingsStore(tmp_path), disk_service=FakeDiskService(), smoke_test=True)
    settings = window.settings_page
    settings.load_settings(window.settings, str(window.store.path))
    settings.server_name.setText("Черновик")
    window._refresh_pages()
    assert settings.server_name.text() == "Черновик"
    assert not settings.save_button.isHidden()

    def unsupported(_client):
        raise CoreApiError(404, "Unsupported endpoint")

    monkeypatch.setattr(CoreClient, "try_health", lambda _client: {"status": "ok"})
    monkeypatch.setattr(CoreClient, "_manager_request", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(CoreClient, "list_maintenance_jobs", unsupported)
    monkeypatch.setattr(CoreClient, "server_mode", lambda _client: {"mode": "read_only"})
    window._refresh_core_state()
    assert window.core_server_mode["mode"] == "read_only"
    assert window.core_health["status"] == "ok"
    overview = {"counts": {"inbound_active": 2, "outbound_active": 1}}
    window._apply_polled_health({"status": "ok"}, overview)
    assert window.core_transfers == overview
    assert any("Передачи · 3" == action.text() for action in window._nav_actions)
    assert settings.server_name.text() == "Черновик"
    app.processEvents()
    window.close()


def test_network_settings_do_not_stop_transfers_and_roll_back_on_failed_start(tmp_path, monkeypatch) -> None:
    QApplication.instance() or QApplication([])
    window = MainWindow(store=SettingsStore(tmp_path), disk_service=FakeDiskService(), smoke_test=True)
    settings = window.settings_page
    old_config = window.core_client.config
    monkeypatch.setattr(type(old_config), "persist", lambda _config: None)
    window.core_health = {"status": "ok"}
    settings.load_settings(window.settings, str(window.store.path))
    settings.lan_port.setValue(old_config.lan_port + 10)
    values = settings._settings_payload()
    stopped = []
    monkeypatch.setattr(CoreSupervisor, "stop", lambda self: stopped.append(self.config.lan_port) or True)
    monkeypatch.setattr(window, "_can_auto_update_server", lambda: False)
    window.save_general_settings(values)
    assert not stopped
    assert window.settings.lan_port == old_config.lan_port

    started = []

    def start(supervisor):
        started.append(supervisor.config.lan_port)
        if supervisor.config.lan_port != old_config.lan_port:
            raise CoreUnavailable("test startup failure")
        return {"status": "ok"}

    monkeypatch.setattr(window, "_can_auto_update_server", lambda: True)
    monkeypatch.setattr(CoreSupervisor, "start", start)
    monkeypatch.setattr(window, "_refresh_pages", lambda: None)
    window.save_general_settings(values)
    assert started == [old_config.lan_port + 10, old_config.lan_port]
    assert window.core_health == {"status": "ok"}
    assert window.core_client.config == old_config
    assert window.settings.lan_port == old_config.lan_port
    assert not settings.save_button.isHidden()
    window.close()
