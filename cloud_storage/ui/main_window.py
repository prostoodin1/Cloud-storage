from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve,
    QObject,
    QPropertyAnimation,
    QRunnable,
    Qt,
    QThreadPool,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from cloud_storage import __version__
from cloud_storage.core.config import CoreConfig
from cloud_storage.help.knowledge import KnowledgeBase
from cloud_storage.help.page import HelpPage
from cloud_storage.models import (
    AppSettings,
    DiskConfiguration,
    DiskMode,
    DiskRole,
    DiskSnapshot,
)
from cloud_storage.pairing import build_pairing_uri, build_server_code
from cloud_storage.services.audit_log import AuditLog
from cloud_storage.services.core_client import (
    CoreApiError,
    CoreClient,
    CoreSupervisor,
    CoreUnavailable,
)
from cloud_storage.services.disk_service import DiskService, mark_missing_disks
from cloud_storage.services.password_vault import ManagerPasswordVault
from cloud_storage.services.settings_store import SettingsStore
from cloud_storage.ui.connection_page import ConnectionPage
from cloud_storage.ui.control_page import ControlCenterPage
from cloud_storage.ui.dialogs import (
    CreateUserDialog,
    DiskDetailDialog,
    InvitationDialog,
    PasswordDialog,
    SetupDialog,
    SpaceDialog,
    UserEditDialog,
)
from cloud_storage.ui.experience import (
    ActionButton,
    LinkPage,
    LivingSurface,
    ServerOverview,
    StorageHome,
    brand_mark,
)
from cloud_storage.ui.launcher import ManagerLauncher
from cloud_storage.ui.navigation import NavigationCapsule
from cloud_storage.ui.network_share_page import NetworkSharePage
from cloud_storage.ui.onboarding import (
    AccountDialog,
    DevicesDialog,
    NetworkSetupDialog,
    PortalSettingsDialog,
)
from cloud_storage.ui.pages import DashboardPage, DisksPage, SettingsPage
from cloud_storage.ui.transfer_page import TransfersPage
from cloud_storage.ui.update_page import UpdatePage
from cloud_storage.ui.widgets import apply_context_tooltips


class _CoreHealthSignals(QObject):
    completed = Signal(object, object)
    finished = Signal()


class _CoreHealthTask(QRunnable):
    def __init__(self, client: CoreClient) -> None:
        super().__init__()
        self.client = client
        self.signals = _CoreHealthSignals()

    def run(self) -> None:
        health = None
        transfers = None
        try:
            health = self.client.try_health(timeout=0.4)
            if health:
                transfers = self.client.transfers(limit=100)
                health["identity"] = self.client.identity_status()
        except Exception:  # Background health polling must never terminate the UI.
            pass
        finally:
            self.signals.completed.emit(health, transfers)
            self.signals.finished.emit()


class _StartupSignals(QObject):
    stage = Signal(str)
    completed = Signal(object, object, str)


class _StartupTask(QRunnable):
    def __init__(self, supervisor: CoreSupervisor, disks: DiskService) -> None:
        super().__init__()
        self.supervisor = supervisor
        self.disks = disks
        self.signals = _StartupSignals()

    def run(self) -> None:
        self.signals.stage.emit("Подключаемся к хранилищу…")
        try:
            health = self.supervisor.ensure_available()
        except (CoreApiError, CoreUnavailable, OSError):
            health = None
        self.signals.stage.emit("Проверяем накопители…")
        try:
            disks = self.disks.discover()
        except Exception as exc:  # Keep the launcher available if discovery fails.
            self.signals.completed.emit(health, None, str(exc))
        else:
            self.signals.completed.emit(health, disks, "")


class _TunnelEnableSignals(QObject):
    completed = Signal(str, str)


class _TunnelEnableTask(QRunnable):
    def __init__(self, client: CoreClient, provider_id: str, token: str) -> None:
        super().__init__()
        self.client, self.provider_id, self.token = client, provider_id, token
        self.signals = _TunnelEnableSignals()

    def run(self) -> None:
        error = ""
        try:
            self.client.enable_tunnel(self.provider_id, self.token)
        except (CoreApiError, CoreUnavailable, ValueError) as exc:
            error = str(exc).replace(self.token, "[скрыто]")
        finally:
            self.token = ""
        self.signals.completed.emit(self.provider_id, error)


class MainWindow(QMainWindow):
    def __init__(
        self,
        store: SettingsStore | None = None,
        disk_service: DiskService | None = None,
        *,
        smoke_test: bool = False,
    ) -> None:
        super().__init__()
        custom_store = store is not None
        self.store = store or SettingsStore()
        self.settings: AppSettings = self.store.load()
        self.audit = AuditLog(self.store.data_directory)
        self.password_vault = ManagerPasswordVault(self.store.data_directory)
        self.knowledge = KnowledgeBase(self.store.data_directory / "knowledge.db")
        self.disk_service = disk_service or DiskService()
        environment_config = CoreConfig.from_environment()
        core_config = CoreConfig(
            data_directory=(
                self.store.data_directory if custom_store else environment_config.data_directory
            ),
            host=environment_config.host,
            port=environment_config.port,
            lan_enabled=self.settings.lan_enabled,
            lan_host=environment_config.lan_host,
            lan_port=self.settings.lan_port,
            discovery_port=environment_config.discovery_port,
            remote_enabled=self.settings.remote_enabled,
            remote_host=environment_config.remote_host,
            remote_port=self.settings.remote_port,
            remote_public_url=self.settings.remote_public_url,
            remote_pairing_enabled=self.settings.remote_pairing_enabled,
            zrok_enabled=False,
            zrok_host=environment_config.zrok_host,
            zrok_port=self.settings.zrok_port,
            zrok_executable=self.settings.zrok_executable,
            zrok_share_name=self.settings.zrok_share_name,
            cloudflare_enabled=self.settings.cloudflare_enabled,
            cloudflare_host=environment_config.cloudflare_host,
            cloudflare_port=self.settings.cloudflare_port,
            cloudflare_executable=self.settings.cloudflare_executable,
            cloudflare_public_url=self.settings.cloudflare_public_url,
            server_name=self.settings.server_name,
            max_upload_bytes=environment_config.max_upload_bytes,
            pairing_ttl_seconds=environment_config.pairing_ttl_seconds,
        )
        self.core_client = CoreClient(core_config)
        self.core_supervisor = CoreSupervisor(self.core_client)
        self.core_health: dict | None = None
        self.core_summary: dict | None = None
        self.core_traffic: dict = {}
        self.traffic_period = "30d"
        self.core_network: dict = {}
        self.core_users: list[dict] = []
        self.core_spaces: list[dict] = []
        self.core_devices: list[dict] = []
        self.core_audit: list[dict] = []
        self.core_storage_roots: list[dict] = []
        self.core_storage_readiness: dict = {}
        self.core_maintenance_jobs: list[dict] = []
        self.core_backup_jobs: list[dict] = []
        self.core_restore_jobs: list[dict] = []
        self.core_backup_automation: dict = {"policies": [], "verifications": []}
        self.core_mirror_state: dict = {"roots": [], "jobs": []}
        self.core_diagnostics: dict = {}
        self.core_tunnels: dict = {"zrok": {"enabled": False, "state": "disabled"}}
        self.core_automation: dict = {"rules": [], "runs": []}
        self.core_notifications: list[dict] = []
        self.core_integrations: dict = {"plugins": []}
        self.core_control: dict = {}
        self.core_transfers: dict = {
            "settings": {},
            "inbound": [],
            "outbound": [],
            "counts": {},
        }
        self.core_server_mode: dict = {
            "mode": "normal",
            "reason": "",
            "changed_at": "",
        }
        self.disks: list[DiskSnapshot] = []
        self._disk_reminder_hidden = False
        self._setup_banner_hidden = False
        self._nav_actions: list[QAction] = []
        self._nav_pages: list[QWidget] = []
        self._primary_navigation: dict[QWidget, QPushButton] = {}
        self._health_task: _CoreHealthTask | None = None
        self._startup_task: _StartupTask | None = None
        self._startup_needs_refresh = False
        self._pairing_user_id = ""

        self.setWindowTitle(f"Cloud Storage Server Manager · {__version__}")
        self.setMinimumSize(1040, 700)
        self.resize(1380, 860)
        self._build_ui()
        apply_context_tooltips(self)
        self._connect_pages()

        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self._poll_core_health)
        if not smoke_test:
            QTimer.singleShot(0, self._start_launcher)
        else:
            self._show_page(self.dashboard_page)

    def _start_launcher(self) -> None:
        task = _StartupTask(self.core_supervisor, self.disk_service)
        self._startup_task = task
        task.signals.stage.connect(self.launcher.stage.setText)
        task.signals.completed.connect(self._finish_launcher)
        QThreadPool.globalInstance().start(task)
        QTimer.singleShot(1500, self._open_workspace_during_startup)

    def _open_workspace_during_startup(self) -> None:
        if self._startup_task is not None and self.screens.currentWidget() is self.launcher:
            self._show_page(self.dashboard_page)
            self.statusBar().showMessage("Подключаем хранилище в фоне…")

    def _finish_launcher(self, health: object, disks: object, error: str) -> None:
        self._startup_task = None
        self.core_health = health if isinstance(health, dict) else None
        if disks is not None:
            self._apply_discovered_disks(disks)
        if error:
            self.audit.record("disk.scan.failed", f"Ошибка обнаружения дисков: {error}", "warning")
        message = (
            "Не удалось проверить накопители. Откройте «Диски» для повторной проверки."
            if error
            else "Хранилище пока недоступно. Статус обновится автоматически."
            if self.core_health is None
            else ""
        )
        self._startup_needs_refresh = True
        current_page = (
            self.stack.currentWidget()
            if self.screens.currentWidget() is self.workspace
            else self.dashboard_page
        )
        self._show_page(current_page)
        self.statusBar().clearMessage()
        if message:
            self.statusBar().showMessage(message, 10000)
        self._reset_refresh_timer()

    def _build_ui(self) -> None:
        root = LivingSurface()
        root.setObjectName("AppRoot")
        self.workspace = root
        self.screens = QStackedWidget()
        self.launcher = ManagerLauncher()
        self.screens.addWidget(self.launcher)
        self.screens.addWidget(root)
        self.setCentralWidget(self.screens)
        root.setStyleSheet("""
            QWidget#AppRoot { background: transparent; }
            QFrame[card="true"] { background: #151a21; border: 1px solid #303943;
                border-radius: 14px; }
            QLabel#BrandMark { color: #2d2415; background: #f2cf8b; border-radius: 10px; }
        """)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(20, 14, 20, 12)
        layout.setSpacing(12)
        brand = QHBoxLayout()
        mark = brand_mark()
        name_box = QVBoxLayout()
        name = QLabel("CLOUD STORAGE")
        name.setObjectName("Brand")
        beta = QLabel(f"SERVER MANAGER · {__version__}")
        beta.setProperty("muted", True)
        beta.setStyleSheet("font-size: 10px;")
        name_box.addWidget(name)
        name_box.addWidget(beta)
        brand.addWidget(mark)
        brand.addLayout(name_box, 1)
        layout.addLayout(brand)

        self.stack = QStackedWidget()
        self.page_opacity = QGraphicsOpacityEffect(self.stack)
        self.page_opacity.setEnabled(False)
        self.stack.setGraphicsEffect(self.page_opacity)
        self.page_transition = QPropertyAnimation(self.page_opacity, b"opacity", self)
        self.page_transition.setDuration(190)
        self.page_transition.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.page_transition.setStartValue(0.60)
        self.page_transition.setEndValue(1.0)
        self.page_transition.finished.connect(lambda: self.page_opacity.setEnabled(False))
        self.dashboard_page = DashboardPage()
        self.connection_page = ConnectionPage()
        self.network_share_page = NetworkSharePage()
        self.disks_page = DisksPage()
        self.transfers_page = TransfersPage("all")
        self.receive_page = self.transfers_page
        self.send_page = self.transfers_page
        self.control_page = ControlCenterPage()
        self.settings_page = SettingsPage()
        self.update_page = UpdatePage(
            "server",
            self.store.data_directory,
            can_auto_install=self._can_auto_update_server,
        )
        self.update_page.status_changed.connect(self.statusBar().showMessage)
        self.help_page = HelpPage(self.knowledge, "server")
        self.help_page.open_logs_requested.connect(self.open_logs_directory)
        self.overview_page = ServerOverview()
        self.storage_home = StorageHome()
        self.overview_page.setup_requested.connect(self.open_identity_setup)
        self.overview_page.invite_requested.connect(self.open_identity_members)
        self.overview_page.files_requested.connect(self.open_identity_files)
        self.overview_page.storage_requested.connect(lambda: self._show_page(self.storage_home))
        self.overview_page.transfers_requested.connect(lambda: self._show_page(self.transfers_page))
        self.storage_home.setup_requested.connect(self.open_identity_setup)
        self.storage_home.advanced_requested.connect(lambda: self._show_page(self.disks_page))
        self.members_home = LinkPage(
            "Участники",
            "Доступ к серверу выдаётся приглашением. Логин и пароль человек задаёт сам.",
            [
                (
                    "Пригласить и управлять доступом",
                    "В кабинете: участники, ссылки приглашений, объём и права.",
                    self.open_identity_members,
                ),
                (
                    "Подключить аккаунт владельца",
                    "Привяжите этот компьютер к единому аккаунту.",
                    self.open_identity_setup,
                ),
            ],
        )
        self.settings_home = LinkPage(
            "Настройки",
            "Аккаунт, обслуживание и дополнительные возможности.",
            [
                (
                    "Аккаунт и безопасность",
                    "Почта, защита входа и список устройств.",
                    self.open_identity_account,
                ),
                (
                    "Обновления",
                    "Проверить и установить новую версию.",
                    lambda: self._show_page(self.update_page),
                ),
                (
                    "Дополнительно",
                    "Автозапуск, резервные копии, прежние подключения и диагностика.",
                    self.open_advanced_settings,
                ),
            ],
        )
        for page in (self.overview_page, self.storage_home, self.members_home, self.settings_home):
            self.stack.addWidget(page)
        self.quick_navigation = NavigationCapsule()
        self.quick_navigation.setText("Ещё  ▴")
        self.navigation_menu = self.quick_navigation.navigation_menu
        for label, page in (
            ("Обзор", self.overview_page),
            ("Подключение", self.connection_page),
            ("Диски", self.disks_page),
            ("Передачи", self.transfers_page),
            ("Настройки", self.settings_page),
            ("Обновления", self.update_page),
            ("Помощь", self.help_page),
            ("Система", self.control_page),
            ("Сетевой диск", self.network_share_page),
        ):
            page.setProperty("navigationTitle", label)
            action = self.navigation_menu.addAction(label)
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False, target=page: self._show_page(target))
            self._nav_actions.append(action)
            self._nav_pages.append(page)
            self.stack.addWidget(page)
        self._nav_actions[0].setChecked(True)
        layout.addWidget(self.stack, 1)
        navigation = QHBoxLayout()
        navigation.addStretch()
        for title, page in (
            ("Обзор", self.overview_page),
            ("Хранилище", self.storage_home),
            ("Участники", self.members_home),
            ("Настройки", self.settings_home),
        ):
            page.setProperty("navigationTitle", title)
            button = ActionButton(title)
            button.setCheckable(True)
            button.setMinimumHeight(44)
            button.setStyleSheet(
                "QPushButton:checked { color: #bdf46a; background: #263322; border-color: #bdf46a; }"
            )
            button.clicked.connect(lambda _checked=False, target=page: self._show_page(target))
            self._primary_navigation[page] = button
            navigation.addWidget(button)
        self.quick_navigation.hide()
        navigation.addStretch()
        layout.addLayout(navigation)

    def _connect_pages(self) -> None:
        self.dashboard_page.setup_requested.connect(self.open_setup)
        self.dashboard_page.start_panel.setup_requested.connect(self.open_start_wizard)
        self.dashboard_page.start_panel.account_requested.connect(self.create_simple_account)
        self.dashboard_page.start_panel.invite_requested.connect(self.invite_network_member)
        self.dashboard_page.start_panel.accounts_requested.connect(self.open_accounts_page)
        self.dashboard_page.start_panel.devices_requested.connect(self.open_new_devices)
        self.dashboard_page.start_panel.portal_requested.connect(self.open_portal_settings)
        self.dashboard_page.start_panel.identity_requested.connect(self.open_identity_setup)
        self.dashboard_page.remind_later_requested.connect(self.hide_setup_reminder)
        self.dashboard_page.traffic_period_changed.connect(self._set_traffic_period)
        self.dashboard_page.connection_check_requested.connect(self._show_connection_check)
        self.dashboard_page.transfers_requested.connect(
            lambda: self._show_page(self.transfers_page)
        )
        self.dashboard_page.web_open_requested.connect(
            lambda: self.connection_page.panel.web_open.click()
        )
        self.dashboard_page.web_copy_requested.connect(
            lambda: self.connection_page.panel.web_copy.click()
        )
        self.connection_page.panel.generation_requested.connect(self.generate_connection_code)
        self.connection_page.panel.create_user_requested.connect(self.add_user)
        self.connection_page.panel.edit_user_requested.connect(self.edit_user)
        self.connection_page.panel.delete_user_requested.connect(self.delete_user_access)
        self.connection_page.panel.reset_password_requested.connect(self.reset_user_password)
        self.connection_page.panel.email_access_requested.connect(self.send_user_access_email)
        self.connection_page.panel.refresh_button.clicked.connect(self.refresh_core)
        self.connection_page.panel.dynamic_target_requested.connect(self.select_pairing_user)
        self.disks_page.disk_selected.connect(self.open_disk)
        self.disks_page.disk_action_requested.connect(self.run_disk_action)
        self.disks_page.refresh_requested.connect(self.refresh_disks)
        self.disks_page.configure_first_requested.connect(self.configure_first_unconfigured)
        self.disks_page.remind_later_requested.connect(self.hide_disk_reminder)
        self.disks_page.ignore_unconfigured_requested.connect(self.ignore_unconfigured)
        self.disks_page.create_space_requested.connect(self.create_space)
        self.disks_page.edit_space_requested.connect(self.edit_space)
        self.disks_page.edit_personal_requested.connect(self.edit_user)
        self.disks_page.archive_space_requested.connect(self.archive_space)
        self.transfers_page.refresh_requested.connect(self.refresh_core)
        self.transfers_page.retry_requested.connect(self.retry_transfer)
        self.control_page.refresh_requested.connect(self.refresh_core)
        self.control_page.settings_save_requested.connect(self.save_control_settings)
        self.control_page.preset_requested.connect(self.apply_system_preset)
        self.control_page.template_requested.connect(self.install_automation_template)
        self.control_page.report_requested.connect(self.create_control_report)
        self.control_page.cell_create_requested.connect(self.create_sandbox_cell)
        self.control_page.cell_run_requested.connect(self.run_sandbox_cell)
        self.control_page.open_container_manager_requested.connect(self.open_container_manager)
        self.control_page.docker_install_requested.connect(self.install_docker_desktop)
        self.control_page.ssh_enable_requested.connect(self.enable_windows_ssh)
        self.control_page.ssh_disable_requested.connect(self.disable_windows_ssh)
        self.control_page.open_updates_requested.connect(lambda: self._show_page(self.update_page))
        self.control_page.open_network_settings_requested.connect(self._open_network_settings)
        self.control_page.integration_test_requested.connect(self.test_integration)
        self.control_page.wake_on_lan_requested.connect(self.send_wake_on_lan)
        self.help_page.navigate_requested.connect(self.navigate_to_route)
        self.settings_page.save_requested.connect(self.save_general_settings)
        self.settings_page.advanced_mode_changed.connect(self.save_advanced_mode)
        self.settings_page.refresh_requested.connect(self.refresh_disks)
        self.settings_page.core_refresh_requested.connect(self.refresh_core)
        self.settings_page.dynamic_target_requested.connect(self.select_pairing_user)
        self.settings_page.add_user_requested.connect(self.add_user)
        self.settings_page.invitation_requested.connect(self.create_invitation)
        self.settings_page.reset_password_requested.connect(self.reset_user_password)
        self.settings_page.approve_device_requested.connect(self.approve_device)
        self.settings_page.revoke_device_requested.connect(self.revoke_device)
        self.settings_page.migration_requested.connect(self.start_migration)
        self.settings_page.maintenance_refresh_requested.connect(self.refresh_core)
        self.settings_page.maintenance_resume_requested.connect(self.resume_maintenance_job)
        self.settings_page.maintenance_cancel_requested.connect(self.cancel_maintenance_job)
        self.settings_page.backup_requested.connect(self.start_backup)
        self.settings_page.backup_resume_requested.connect(self.resume_backup)
        self.settings_page.backup_cancel_requested.connect(self.cancel_backup)
        self.settings_page.backup_policy_requested.connect(self.save_backup_policy)
        self.settings_page.backup_policy_run_requested.connect(self.run_backup_policy)
        self.settings_page.backup_verify_requested.connect(self.verify_backup)
        self.settings_page.backup_verification_cancel_requested.connect(
            self.cancel_backup_verification
        )
        self.settings_page.restore_requested.connect(self.start_restore)
        self.settings_page.restore_resume_requested.connect(self.resume_restore)
        self.settings_page.restore_cancel_requested.connect(self.cancel_restore)
        self.settings_page.server_read_only_requested.connect(self.enter_read_only_mode)
        self.settings_page.server_normal_requested.connect(self.leave_read_only_mode)
        self.settings_page.mirror_reconcile_requested.connect(self.reconcile_mirror)
        self.settings_page.mirror_resume_requested.connect(self.resume_mirror_job)
        self.settings_page.mirror_cancel_requested.connect(self.cancel_mirror_job)
        self.settings_page.diagnostics_quick_requested.connect(
            lambda: self.start_diagnostic_scan("quick")
        )
        self.settings_page.diagnostics_full_requested.connect(
            lambda: self.start_diagnostic_scan("full")
        )
        self.settings_page.diagnostic_remediation_requested.connect(
            self.remediate_diagnostic_incident
        )
        self.settings_page.tunnel_restart_requested.connect(self.restart_tunnel)
        self.settings_page.tunnel_install_requested.connect(self.install_tunnel)
        self.settings_page.tunnel_enable_requested.connect(self.enable_tunnel)
        self.settings_page.support_bundle_requested.connect(self.export_support_bundle)
        self.settings_page.automation_rule_create_requested.connect(self.create_automation_rule)
        self.settings_page.automation_rule_update_requested.connect(self.update_automation_rule)
        self.settings_page.automation_rule_delete_requested.connect(self.delete_automation_rule)
        self.settings_page.automation_evaluate_requested.connect(self.evaluate_automation)
        self.settings_page.automation_preview_requested.connect(self.preview_automation)
        self.settings_page.automation_rule_preview_requested.connect(self.preview_automation_rule)
        self.settings_page.automation_settings_requested.connect(self.update_automation_settings)
        self.settings_page.notification_acknowledge_requested.connect(self.acknowledge_notification)
        self.settings_page.integration_test_requested.connect(self.test_integration)
        self.settings_page.open_updates_requested.connect(lambda: self._show_page(self.update_page))
        self.settings_page.disks_requested.connect(lambda: self._show_page(self.disks_page))
        self.settings_page.system_section_requested.connect(self._open_system_section)
        self.settings_page.connection_generation_requested.connect(self.generate_connection_code)
        self.settings_page.open_logs_requested.connect(self.open_logs_directory)

    def _show_connection_check(self) -> None:
        try:
            health = self.core_client.health()
        except (CoreApiError, CoreUnavailable):
            health = None
        lines = ["Локальный API: отвечает" if health is not None else "Локальный API: нет ответа"]
        cloudflare = (health or {}).get("cloudflare") or {}
        if health is None:
            lines.append("Публичный HTTPS: не проверен")
        elif not cloudflare.get("enabled"):
            lines.append("Публичный HTTPS: Cloudflare Tunnel не настроен")
        elif cloudflare.get("state") == "online" and cloudflare.get("public_url"):
            lines.append("Публичный HTTPS: сервер подтвердил доступность")
        else:
            lines.append("Публичный HTTPS: сервер ещё не подтвердил доступность")
        try:
            storage = self.core_client.storage_readiness() if health is not None else {}
        except (CoreApiError, CoreUnavailable):
            storage = {}
        if not storage:
            lines.append("Хранилище: запись не проверена")
        elif storage.get("ready"):
            lines.append("Хранилище: готово к записи")
        else:
            lines.append("Хранилище: запись недоступна, проверьте раздел «Диски»")
        report = "\n".join(lines)
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Проверка подключения")
        dialog.setText(report)
        copy_button = dialog.addButton("Копировать отчёт", QMessageBox.ButtonRole.ActionRole)
        dialog.addButton(QMessageBox.StandardButton.Close)
        dialog.exec()
        if dialog.clickedButton() is copy_button:
            QApplication.clipboard().setText(report)

    def _can_auto_update_server(self) -> bool:
        # Query current state rather than a possibly stale UI snapshot. The
        # elevated installer stops Core after UAC approval; cancelling UAC must
        # not leave the running server stopped by the manager.
        try:
            counts = self.core_client.transfers(limit=100)["counts"]
            return int(counts["inbound_active"]) == 0 and int(counts["outbound_active"]) == 0
        except (CoreApiError, CoreUnavailable, OSError, KeyError, TypeError, ValueError):
            return False

    def _show_page(self, page: QWidget) -> None:
        if page is self.dashboard_page:
            page = self.overview_page
        changed = (
            self.screens.currentWidget() is not self.workspace
            or self.stack.currentWidget() is not page
        )
        self.screens.setCurrentWidget(self.workspace)
        self.stack.setCurrentWidget(page)
        if changed and self.isVisible() and QApplication.isEffectEnabled(Qt.UIEffect.UI_FadeMenu):
            self.page_transition.stop()
            self.page_opacity.setOpacity(0.60)
            self.page_opacity.setEnabled(True)
            self.page_transition.start()
        for action, target in zip(self._nav_actions, self._nav_pages, strict=True):
            action.setChecked(target is page)
        for target, button in self._primary_navigation.items():
            button.setChecked(target is page)
        self.quick_navigation.setAccessibleDescription(
            f"Текущий раздел: {page.property('navigationTitle')}"
        )
        if self._startup_needs_refresh:
            self._startup_needs_refresh = False
            QTimer.singleShot(0, self.refresh_core)

    def _open_system_section(self, route: str) -> None:
        self.control_page.open_tab(route)
        self._show_page(self.control_page)

    def create_simple_account(self) -> None:
        if not self.core_health:
            QMessageBox.information(
                self, "Сервер ещё запускается", "Дождитесь статуса «Работает» и повторите."
            )
            return
        dialog = AccountDialog(self.core_client, self.core_users, self)
        dialog.exec()
        if dialog.created:
            self.refresh_core()

    def open_accounts_page(self) -> None:
        self.connection_page.panel._toggle_users(True)
        self._show_page(self.connection_page)

    def open_portal_settings(self):
        if not self.core_health:
            return
        from cloud_storage.deployment import CLOUD_ORIGIN

        origin = (
            self.core_client.config.cloudflare_public_url
            or self.core_client.config.remote_public_url
            or CLOUD_ORIGIN
        )
        try:
            PortalSettingsDialog(self.core_client, origin, self).exec()
        except Exception as error:
            QMessageBox.warning(self, "Сайт недоступен", str(error))

    def open_identity_setup(self):
        from cloud_storage.ui.identity_setup import IdentitySetupDialog

        if not self.core_health:
            QMessageBox.warning(self, "Сервер недоступен", "Сначала запустите службу сервера.")
            return
        IdentitySetupDialog(self.core_client, self).exec()
        self.refresh_core()

    def open_identity_account(self):
        from cloud_storage.client.identity import IDENTITY_ORIGIN

        QDesktopServices.openUrl(QUrl(IDENTITY_ORIGIN + "/account/#view=account"))

    def open_identity_files(self):
        from cloud_storage.client.identity import IDENTITY_ORIGIN

        QDesktopServices.openUrl(QUrl(IDENTITY_ORIGIN + "/account/"))

    def open_identity_members(self):
        if not getattr(self, "core_identity", {}).get("enabled"):
            self.open_identity_setup()
            return
        from urllib.parse import urlencode

        from cloud_storage.client.identity import IDENTITY_ORIGIN

        QDesktopServices.openUrl(
            QUrl(
                IDENTITY_ORIGIN
                + "/account/#"
                + urlencode({"view": "members", "server": self.core_identity["server_id"]})
            )
        )

    def open_advanced_settings(self):
        menu = QMenu(self)
        for label, page in [
            ("Обслуживание и резервные копии", self.settings_page),
            ("Прежние подключения", self.connection_page),
            ("Системный сетевой диск", self.network_share_page),
            ("Диагностика и система", self.control_page),
            ("Помощь", self.help_page),
        ]:
            menu.addAction(label, lambda checked=False, target=page: self._show_page(target))
        menu.exec(self.mapToGlobal(self.rect().center()))

    def open_new_devices(self):
        if not self.core_health:
            return
        DevicesDialog(self.core_client, self.core_devices, self).exec()
        self.refresh_core()

    def open_start_wizard(self) -> None:
        self._open_start_wizard(False)

    def invite_network_member(self) -> None:
        self._open_start_wizard(True)

    def _open_start_wizard(self, invitation_only: bool) -> None:
        if not self.core_health:
            QMessageBox.information(
                self, "Сервер ещё запускается", "Дождитесь статуса «Работает» и повторите."
            )
            return
        internet = any(
            isinstance(self.core_tunnels.get(provider), dict)
            and self.core_tunnels[provider].get("state") == "online"
            for provider in ("cloudflare", "zrok")
        )
        internet = internet or bool(
            self.core_client.config.remote_enabled and self.core_client.config.remote_public_url
        )
        dialog = NetworkSetupDialog(
            self.core_client,
            self.core_users,
            self.settings.server_name,
            self.core_network,
            internet,
            self._open_network_settings,
            self,
            storage_ready=self.core_storage_readiness.get("ready"),
        )
        if invitation_only and self.core_network.get("configured"):
            dialog.show_step(2)
        dialog.exec()
        self.refresh_core()

    def _open_network_settings(self) -> None:
        self.settings_page.show_section("Сеть")
        self._show_page(self.settings_page)

    def open_container_manager(self) -> None:
        if getattr(sys, "frozen", False):
            install_root = Path(sys.executable).resolve().parent.parent
            candidates = [
                install_root / "ContainerManager" / "CloudStorageContainerManager.exe",
                install_root / "CloudStorageContainerManager" / "CloudStorageContainerManager.exe",
            ]
            executable = next((path for path in candidates if path.exists()), candidates[0])
            command = [str(executable)]
            if not executable.exists():
                QMessageBox.warning(
                    self,
                    "Менеджер контейнеров не найден",
                    f"Переустановите Server Manager: отсутствует {executable}",
                )
                return
        else:
            command = [sys.executable, "-m", "cloud_storage.container_manager.main"]
        arguments: dict[str, object] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            arguments["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            subprocess.Popen(command, **arguments)
        except OSError as exc:
            QMessageBox.warning(self, "Не удалось открыть контейнеры", str(exc))

    def navigate_to_route(self, route: str) -> None:
        routes = {
            "dashboard": self.dashboard_page,
            "connection": self.connection_page,
            "disks": self.disks_page,
            "receive": self.receive_page,
            "send": self.send_page,
            "transfers": self.transfers_page,
            "system": self.control_page,
            "settings": self.settings_page,
            "updates": self.update_page,
            "help": self.help_page,
        }
        self._show_page(routes.get(route, self.help_page))

    def refresh_disks(self) -> None:
        self._refresh_core_state()
        try:
            discovered = self.disk_service.discover()
        except Exception as exc:  # UI boundary: discovery failures must not crash the manager
            self.audit.record("disk.scan.failed", f"Ошибка обнаружения дисков: {exc}", "warning")
            QMessageBox.warning(
                self,
                "Не удалось обновить диски",
                "Менеджер продолжит работу с последними данными. Подробность записана в журнал.",
            )
            self._refresh_pages()
            return
        self._apply_discovered_disks(discovered)
        self._refresh_pages()

    def _apply_discovered_disks(self, discovered: list[DiskSnapshot]) -> None:
        discovered = [disk for disk in discovered if disk.id not in self.settings.removed_disk_ids]
        self._reconcile_disk_identities(discovered)
        new_ids = [item.id for item in discovered if item.id not in self.settings.known_disk_ids]
        if new_ids:
            self.settings.known_disk_ids.extend(new_ids)
            self.settings.known_disk_ids = list(dict.fromkeys(self.settings.known_disk_ids))
            for disk in discovered:
                if disk.id in new_ids:
                    self.audit.record(
                        "disk.discovered",
                        f"Обнаружен накопитель {disk.label or disk.mountpoint} ({disk.mountpoint})",
                    )
            self.store.save(self.settings)
        self.disks = mark_missing_disks(discovered, self.settings)

    def _reconcile_disk_identities(self, discovered: list[DiskSnapshot]) -> None:
        """Move saved roles when Windows reports the same volume under a new transient id."""
        changed = False
        for disk in discovered:
            if disk.id in self.settings.disk_configurations:
                continue
            mount = os.path.normcase(os.path.abspath(disk.mountpoint))
            serial = (disk.serial or "").strip().casefold()
            matches: list[str] = []
            for old_id, config in self.settings.disk_configurations.items():
                old_mount = (
                    os.path.normcase(os.path.abspath(config.identity_mountpoint))
                    if config.identity_mountpoint
                    else ""
                )
                old_serial = config.identity_serial.strip().casefold()
                if (serial and old_serial == serial) or (old_mount and old_mount == mount):
                    matches.append(old_id)
            if len(matches) != 1:
                continue
            old_id = matches[0]
            config = self.settings.disk_configurations.pop(old_id)
            config.identity_mountpoint = disk.mountpoint
            config.identity_device = disk.device
            config.identity_serial = disk.serial or ""
            self.settings.disk_configurations[disk.id] = config
            self.settings.known_disk_ids = [
                disk.id if item == old_id else item for item in self.settings.known_disk_ids
            ]
            self.settings.ignored_disk_ids = [
                disk.id if item == old_id else item for item in self.settings.ignored_disk_ids
            ]
            self.audit.record(
                "disk.identity.migrated",
                f"Восстановлено назначение диска {disk.mountpoint} после смены системного ID",
            )
            changed = True
        if changed:
            self.store.save(self.settings)

    def _refresh_pages(self) -> None:
        self.overview_page.update_state(
            self.settings.server_name,
            self.core_health,
            self.core_storage_readiness,
            getattr(self, "core_identity", {}),
        )
        self.storage_home.update_state(self.core_storage_readiness)
        self.dashboard_page.start_panel.set_state(
            self.core_users, bool(self.core_health), self.core_network, self.core_devices
        )
        events = self.audit.recent()
        if self._pairing_user_id and not any(
            user.get("id") == self._pairing_user_id and user.get("enabled", True)
            for user in self.core_users
        ):
            self._pairing_user_id = ""
        dynamic_pairing: dict[str, object] = {}
        if self.core_health is not None:
            try:
                dynamic_pairing = self.core_client.dynamic_pairing_code(self._pairing_user_id)
                if (
                    self._pairing_user_id
                    and dynamic_pairing.get("user_id") != self._pairing_user_id
                ):
                    dynamic_pairing = {
                        "error": "Для кода выбранного пользователя обновите приложение на сервере."
                    }
            except CoreApiError as exc:
                dynamic_pairing = {"error": exc.detail}
            except CoreUnavailable:
                dynamic_pairing = {}
        users_for_ui = [
            {
                **user,
                "managed_password": self.password_vault.load(str(user.get("id") or "")),
            }
            for user in self.core_users
            if user.get("id")
        ]
        self.dashboard_page.update_data(
            self.disks,
            self.settings,
            events,
            core_health=self.core_health,
            core_summary=self.core_summary,
            traffic=self.core_traffic,
        )
        self.dashboard_page.set_setup_banner_visible(
            not self.settings.setup_complete and not self._setup_banner_hidden
        )
        self.dashboard_page.set_storage_readiness(
            self.core_storage_readiness,
            online=self.core_health is not None,
        )
        self.disks_page.update_data(
            self.disks,
            self.settings,
            reminder_hidden=self._disk_reminder_hidden,
            spaces=self.core_spaces,
            storage_roots=self.core_storage_roots,
        )
        self.connection_page.panel.set_data(
            self.core_health,
            users_for_ui,
            self.core_tunnels,
        )
        self.connection_page.panel.set_dynamic_code(dynamic_pairing)
        self.dashboard_page.set_web_address(self.connection_page.panel.web_address.text())
        self.settings_page.load_settings(self.settings, str(self.store.path), preserve_edits=True)
        self.settings_page.update_core_data(
            self.core_health,
            self.core_summary,
            users_for_ui,
            self.core_devices,
            self.core_storage_roots,
            self.core_maintenance_jobs,
            self.core_backup_jobs,
            self.core_mirror_state,
            self.core_diagnostics,
            self.core_server_mode,
            self.core_restore_jobs,
            self.core_backup_automation,
            self.core_audit,
            self.core_tunnels,
            self.core_automation,
            self.core_notifications,
            self.core_integrations,
            spaces=self.core_spaces,
        )
        if self.settings_page.connection_panel is not None:
            self.settings_page.connection_panel.set_dynamic_code(dynamic_pairing)
        self._refresh_transfer_widgets()
        self.control_page.update_data(self.core_control, online=self.core_health is not None)
        unconfigured = sum(
            item.available
            and self.settings.configuration_for(item.id).role == DiskRole.UNCONFIGURED
            for item in self.disks
        )
        disk_label = f"Диски · {unconfigured}" if unconfigured else "Диски"
        self._nav_actions[2].setText(disk_label)
        if self.disks_page in self._primary_navigation:
            self._primary_navigation[self.disks_page].setText(disk_label)

    def _refresh_transfer_widgets(self) -> None:
        online = self.core_health is not None
        self.dashboard_page.set_active_transfers(self.core_transfers, online=online)
        self.transfers_page.update_data(self.core_transfers, online=online)
        counts = self.core_transfers.get("counts", {})
        inbound_active = int(counts.get("inbound_active", 0))
        outbound_active = int(counts.get("outbound_active", 0))
        transfer_button_index = next(
            (index for index, page in enumerate(self._nav_pages) if page is self.transfers_page),
            -1,
        )
        active_transfer_count = inbound_active + outbound_active
        if transfer_button_index >= 0:
            label = f"Передачи · {active_transfer_count}" if active_transfer_count else "Передачи"
            self._nav_actions[transfer_button_index].setText(label)
            if self.transfers_page in self._primary_navigation:
                self._primary_navigation[self.transfers_page].setText(label)

    def _refresh_core_state(self) -> None:
        self.core_health = self.core_client.try_health()
        self.core_summary = None
        self.core_traffic = {}
        self.core_users = []
        self.core_spaces = []
        self.core_devices = []
        self.core_audit = []
        self.core_storage_roots = []
        self.core_storage_readiness = {}
        self.core_identity = {}
        self.core_maintenance_jobs = []
        self.core_backup_jobs = []
        self.core_restore_jobs = []
        self.core_backup_automation = {"policies": [], "verifications": []}
        self.core_mirror_state = {"roots": [], "jobs": []}
        self.core_diagnostics = {}
        self.core_tunnels = {"zrok": {"enabled": False, "state": "disabled"}}
        self.core_automation = {"rules": [], "runs": []}
        self.core_notifications = []
        self.core_integrations = {"plugins": []}
        self.core_control = {}
        self.core_transfers = {
            "settings": {},
            "inbound": [],
            "outbound": [],
            "counts": {},
        }
        self.core_server_mode = {"mode": "normal", "reason": "", "changed_at": ""}
        if not self.core_health:
            return
        client = self.core_client
        reads = (
            ("core_summary", client.summary),
            ("core_traffic", lambda: client.traffic(self.traffic_period)),
            ("core_users", client.list_users),
            ("core_network", lambda: getattr(client, "private_network", lambda: {})()),
            ("core_spaces", client.list_spaces_admin),
            ("core_devices", client.list_devices),
            ("core_audit", lambda: client.list_audit(100)),
            ("core_storage_roots", client.list_storage_roots),
            ("core_maintenance_jobs", client.list_maintenance_jobs),
            ("core_backup_jobs", client.list_backups),
            ("core_restore_jobs", client.list_restores),
            ("core_backup_automation", client.backup_automation),
            ("core_mirror_state", client.mirror_status),
            ("core_diagnostics", client.diagnostics),
            ("core_tunnels", client.tunnels),
            ("core_automation", client.automation),
            ("core_notifications", lambda: client.list_notifications(limit=100)),
            ("core_integrations", client.integrations),
            ("core_control", client.control_center),
            ("core_transfers", lambda: client.transfers(limit=100)),
            ("core_server_mode", client.server_mode),
            ("core_storage_readiness", client.storage_readiness),
            ("core_identity", client.identity_status),
        )
        unavailable = []
        for field, read in reads:
            try:
                setattr(self, field, read())
            except CoreApiError:
                unavailable.append(field)
            except CoreUnavailable:
                unavailable.append(field)
                break
        if unavailable:
            self.audit.record(
                "core.read.failed",
                "Часть данных сервера недоступна: " + ", ".join(unavailable),
                "warning",
            )

    def refresh_core(self) -> None:
        self._refresh_core_state()
        self._refresh_pages()

    def _set_traffic_period(self, period: str) -> None:
        self.traffic_period = period if period in {"24h", "7d", "30d", "all"} else "30d"
        if not self.core_health:
            return
        try:
            self.core_traffic = self.core_client.traffic(self.traffic_period)
        except (CoreApiError, CoreUnavailable) as exc:
            self.audit.record("core.traffic.failed", str(exc), "warning")
            return
        self._refresh_pages()

    def _poll_core_health(self) -> None:
        """Poll the lightweight endpoint off the UI thread.

        Heavy disk discovery and the full set of administrative endpoints are refreshed on
        startup, after mutations, and when the user presses Refresh. This prevents a periodic
        PowerShell/API burst from freezing open tabs or discarding unsaved edits.
        """

        if self._health_task is not None:
            return
        task = _CoreHealthTask(self.core_client)
        self._health_task = task
        task.signals.completed.connect(self._apply_polled_health)
        task.signals.finished.connect(self._health_poll_finished)
        QThreadPool.globalInstance().start(task)

    def _apply_polled_health(self, health: object, transfers: object) -> None:
        if self._health_task is not None and self._health_task.client is not self.core_client:
            return
        was_online = self.core_health is not None
        now_online = isinstance(health, dict)
        if was_online == now_online:
            if now_online:
                self.core_health = health
                if isinstance(health.get("identity"), dict):
                    self.core_identity = health["identity"]
                    self.core_storage_readiness = self.core_identity.get(
                        "storage", self.core_storage_readiness
                    )
                    self.overview_page.update_state(
                        self.settings.server_name,
                        health,
                        self.core_storage_readiness,
                        self.core_identity,
                    )
                    self.storage_home.update_state(self.core_storage_readiness)
                if isinstance(transfers, dict) and transfers != self.core_transfers:
                    self.core_transfers = transfers
                    self._refresh_transfer_widgets()
            return
        # A state transition is rare and deserves one complete refresh so every page agrees.
        self.refresh_core()

    def _health_poll_finished(self) -> None:
        self._health_task = None

    def add_user(self) -> None:
        if not self.core_health:
            self.statusBar().showMessage("Хранилище пока недоступно. Повторите чуть позже.", 6000)
            return
        dialog = CreateUserDialog(self.core_spaces, self)
        if not dialog.exec():
            return
        values = dialog.values()
        try:
            created = self.core_client.create_user(**values)
            access = created.get("access_package") or {}
            package = access.get("package") or {}
            invitation = (
                {
                    "id": access["invitation_id"],
                    "code": package["one_time_code"],
                    "expires_at": access["expires_at"],
                }
                if access
                else self.core_client.create_invitation(created["user"]["id"])
            )
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Пользователь не создан", self._core_error_text(exc))
            return
        self.audit.record(
            "core.user.created", f"Создан пользователь {created['user']['display_name']}"
        )
        self.password_vault.store(str(created["user"]["id"]), str(values["password"]))
        self._show_invitation(
            invitation["id"],
            created["user"]["display_name"],
            invitation["code"],
            invitation["expires_at"],
            str(created["user"].get("username") or values["username"]),
            str(values["password"]),
            user_id=str(created["user"]["id"]),
            access_path=str(access.get("download_path") or ""),
            email=str(values.get("email") or ""),
        )
        self.refresh_core()

    def create_space(self) -> None:
        if not self.core_health:
            self.statusBar().showMessage("Хранилище пока недоступно. Повторите чуть позже.", 6000)
            return
        dialog = SpaceDialog(self.core_storage_roots, parent=self)
        if not dialog.exec():
            return
        values = dialog.values()
        values.pop("enabled", None)
        try:
            created = self.core_client.create_space(values)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Пространство не создано", self._core_error_text(exc))
            return
        self.audit.record("core.space.created", f"Создано пространство {created.get('name', '')}")
        self.refresh_core()

    def edit_user(self, user_id: str) -> None:
        user = next(
            (item for item in self.core_users if str(item.get("id")) == user_id),
            None,
        )
        if user is None:
            return
        dialog = UserEditDialog(user, self.core_spaces, self)
        if not dialog.exec():
            return
        values, grants = dialog.values()
        try:
            self.core_client.update_user(user_id, values)
            for space_id, capabilities in grants.items():
                self.core_client.set_space_member(space_id, user_id, capabilities)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Пользователь не сохранён", self._core_error_text(exc))
            return
        self.audit.record(
            "core.user.updated", f"Обновлён пользователь {user.get('display_name', '')}"
        )
        self.refresh_core()

    def edit_space(self, space_id: str) -> None:
        space = next(
            (item for item in self.core_spaces if str(item.get("id")) == space_id),
            None,
        )
        if space is None:
            return
        dialog = SpaceDialog(self.core_storage_roots, space, self)
        if not dialog.exec():
            return
        try:
            self.core_client.update_space(space_id, dialog.values())
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Пространство не сохранено", self._core_error_text(exc))
            return
        self.audit.record("core.space.updated", f"Обновлено пространство {space.get('name', '')}")
        self.refresh_core()

    def create_invitation(self, user_id: str, display_name: str) -> None:
        try:
            access = self.core_client.prepare_user_access(user_id, ttl_seconds=604800)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Код не создан", self._core_error_text(exc))
            return
        invitation = access["package"]
        selected_user = next(
            (item for item in self.core_users if str(item.get("id")) == user_id), {}
        )
        self._show_invitation(
            access["invitation_id"],
            display_name,
            invitation["one_time_code"],
            access["expires_at"],
            str(selected_user.get("username") or ""),
            user_id=user_id,
            access_path=str(access.get("download_path") or ""),
            email=str(selected_user.get("email") or ""),
        )

    def generate_connection_code(self, user_id: str, username: str, mode: str) -> None:
        panel = self.connection_page.panel
        endpoint, fingerprint = panel.selected_endpoint(mode)
        if not endpoint:
            panel.show_error("Подходящий защищённый адрес сейчас недоступен.")
            if self.settings_page.connection_panel is not None:
                self.settings_page.connection_panel.show_error(
                    "Подходящий защищённый адрес сейчас недоступен."
                )
            return
        try:
            access = self.core_client.prepare_user_access(user_id, ttl_seconds=900)
            package = access["package"]
            connection_code = build_server_code(endpoint, fingerprint, username)
            alternatives = [
                str(address).rstrip("/")
                for address in package.get("addresses", [])
                if str(address).rstrip("/") != endpoint
                and (mode == "internet" or not str(address).startswith("http://127."))
            ]
            pairing_link = build_pairing_uri(
                package["one_time_code"],
                endpoint,
                fingerprint,
                username,
                alternate_addresses=alternatives,
            )
        except (CoreApiError, CoreUnavailable, ValueError) as exc:
            message = f"Код не создан: {self._core_error_text(exc)}"
            panel.show_error(message)
            if self.settings_page.connection_panel is not None:
                self.settings_page.connection_panel.show_error(message)
            return
        scope = "из любой сети" if mode == "internet" else "в локальной сети"
        detail = (
            f"Готово: ссылка и QR работают {scope} до {access['expires_at']}. "
            "После первого входа устройство появится в списке на подтверждение."
        )
        panel.show_code(connection_code, detail, pairing_link)
        if getattr(self.settings_page, "connection_panel", None) is not None:
            self.settings_page.connection_panel.show_code(connection_code, detail, pairing_link)
        self.audit.record(
            "core.connection_code.created",
            f"Создан код подключения для {username or user_id} ({scope})",
        )

    def reset_user_password(self, user_id: str, display_name: str) -> None:
        dialog = PasswordDialog(display_name, self)
        if not dialog.exec():
            return
        new_password = dialog.value()
        try:
            self.core_client.set_user_password(user_id, new_password)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Пароль не изменён", self._core_error_text(exc))
            return
        self.audit.record(
            "core.user.password.changed", f"Изменён пароль пользователя {display_name}"
        )
        self.password_vault.store(user_id, new_password)
        QMessageBox.information(
            self,
            "Пароль изменён",
            "Новый пароль сохранён и скопирован в буфер обмена. Активные интернет-сессии отозваны.",
        )
        QApplication.clipboard().setText(new_password)
        self.refresh_core()

    def _show_invitation(
        self,
        invitation_id: str,
        display_name: str,
        code: str,
        expires_at: str,
        username: str = "",
        password: str = "",
        user_id: str = "",
        access_path: str = "",
        email: str = "",
    ) -> None:
        lan = self.core_health.get("lan") if self.core_health else None
        remote = self.core_health.get("remote") if self.core_health else None
        endpoints = lan.get("endpoints", []) if lan else []
        use_remote = bool(remote and remote.get("pairing_enabled"))
        dialog = InvitationDialog(
            invitation_id,
            display_name,
            code,
            expires_at,
            (
                str(remote.get("public_url", ""))
                if use_remote
                else str(endpoints[0])
                if endpoints
                else ""
            ),
            (
                str(remote.get("fingerprint", ""))
                if use_remote
                else str(lan.get("fingerprint", ""))
                if lan
                else ""
            ),
            username=username,
            password=password,
            access_path=access_path,
            email=email,
            parent=self,
        )
        dialog.cancel_requested.connect(self.cancel_invitation)
        if user_id:
            dialog.email_requested.connect(
                lambda _invitation_id, recipient: self.send_user_access_email(user_id, recipient)
            )
        dialog.exec()

    def send_user_access_email(self, user_id: str, email: str) -> None:
        try:
            result = self.core_client.prepare_user_access(
                user_id,
                email=email,
                ttl_seconds=604800,
                send_email=True,
            )
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Файл не отправлен", self._core_error_text(exc))
            return
        status = str(result.get("email_status") or "")
        if status == "delivered":
            QMessageBox.information(
                self,
                "Файл отправлен",
                f"Одноразовый файл входа отправлен на {email}. Предыдущий код отозван.",
            )
        elif status == "not-configured":
            QMessageBox.warning(
                self,
                "SMTP не настроен",
                "Настройте Email (SMTP) в разделе «Настройки → Уведомления».",
            )
        else:
            QMessageBox.warning(
                self,
                "Файл не отправлен",
                f"SMTP вернул состояние: {status or 'неизвестная ошибка'}",
            )

    def cancel_invitation(self, invitation_id: str) -> None:
        try:
            cancelled = self.core_client.cancel_invitation(invitation_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Код не отменён", self._core_error_text(exc))
            return
        if cancelled:
            self.audit.record("core.invitation.cancelled", "Код подключения отменён")

    def approve_device(self, device_id: str) -> None:
        try:
            device = self.core_client.approve_device(device_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Устройство не подтверждено", self._core_error_text(exc))
            return
        self.audit.record("core.device.approved", f"Подтверждено устройство {device['name']}")
        self.refresh_core()

    def revoke_device(self, device_id: str) -> None:
        response = QMessageBox.question(
            self,
            "Отключить устройство?",
            "Его токен будет немедленно отозван. Для повторного подключения потребуется новый код.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            device = self.core_client.revoke_device(device_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Устройство не отключено", self._core_error_text(exc))
            return
        self.audit.record("core.device.revoked", f"Отключено устройство {device['name']}")
        self.refresh_core()

    def start_migration(self, source_root_id: str, target_root_id: str, space_id: str = "") -> None:
        response = QMessageBox.question(
            self,
            "Начать перенос?",
            "Core скопирует каждый управляемый объект, проверит размер и SHA-256, затем "
            "переключит метаданные на целевой диск. Исходные объекты останутся страховочными "
            "копиями и не будут удалены автоматически.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            job = self.core_client.create_migration(
                source_root_id, target_root_id, space_id or None
            )
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Перенос не запущен", self._core_error_text(exc))
            return
        self.audit.record(
            "core.storage.migration.started",
            f"Запущен перенос {source_root_id} → {target_root_id}; задание {job['id']}",
        )
        self.refresh_core()

    def retry_transfer(self, transfer_id: str) -> None:
        try:
            self.core_client.retry_transfer(transfer_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(
                self,
                "Перенос не запущен",
                self._core_error_text(exc),
            )
            return
        self.audit.record(
            "core.transfer.retry",
            f"Повторно запущен перенос принятого файла на HDD: {transfer_id}",
        )
        self.refresh_core()

    def resume_maintenance_job(self, job_id: str) -> None:
        try:
            self.core_client.resume_maintenance_job(job_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Задание не продолжено", self._core_error_text(exc))
            return
        self.refresh_core()

    def cancel_maintenance_job(self, job_id: str) -> None:
        response = QMessageBox.question(
            self,
            "Остановить задание?",
            "Уже проверенные и переключённые объекты останутся на целевом диске. "
            "Задание можно будет продолжить позже.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            self.core_client.cancel_maintenance_job(job_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Задание не остановлено", self._core_error_text(exc))
            return
        self.refresh_core()

    def start_backup(self, target_root_id: str) -> None:
        response = QMessageBox.question(
            self,
            "Создать резервный снимок?",
            "Core создаст отдельную копию метаданных и всех управляемых объектов, включая "
            "предыдущие версии. Снимок появится в списке готовых только после полной проверки.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            job = self.core_client.create_backup(target_root_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Снимок не запущен", self._core_error_text(exc))
            return
        self.audit.record(
            "core.backup.started",
            f"Запущен резервный снимок на {target_root_id}; задание {job['id']}",
        )
        self.refresh_core()

    def resume_backup(self, job_id: str) -> None:
        try:
            self.core_client.resume_backup(job_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Снимок не продолжен", self._core_error_text(exc))
            return
        self.refresh_core()

    def cancel_backup(self, job_id: str) -> None:
        response = QMessageBox.question(
            self,
            "Отменить резервный снимок?",
            "Незавершённый staging-каталог будет удалён. Уже готовые снимки не затрагиваются.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            self.core_client.cancel_backup(job_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Снимок не отменён", self._core_error_text(exc))
            return
        self.refresh_core()

    def save_backup_policy(self, values: dict) -> None:
        enabled = bool(values.get("enabled"))
        if enabled:
            response = QMessageBox.warning(
                self,
                "Включить автоматические снимки?",
                f"Core будет создавать снимок каждые {values['interval_hours']} ч, выполнять "
                f"пробное восстановление и хранить последние {values['keep_last']}. Более "
                "старые снимки удаляются только после успешной проверки и записываются в аудит.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if response != QMessageBox.StandardButton.Yes:
                return
        try:
            policy = self.core_client.set_backup_policy(
                str(values["target_root_id"]),
                enabled=enabled,
                interval_hours=int(values["interval_hours"]),
                keep_last=int(values["keep_last"]),
                verification_root_id=values.get("verification_root_id"),
            )
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Автоматизация не сохранена", self._core_error_text(exc))
            return
        self.audit.record(
            "core.backup.policy.updated",
            f"Политика {policy['target_root_id']}: "
            f"{'включена' if policy['enabled'] else 'выключена'}",
        )
        self.refresh_core()

    def run_backup_policy(self, target_root_id: str) -> None:
        response = QMessageBox.question(
            self,
            "Запустить полный цикл сейчас?",
            "Core создаст снимок, выполнит пробное восстановление на выбранном основном "
            "диске и только после успеха применит политику хранения.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            job = self.core_client.run_backup_policy(target_root_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Цикл не запущен", self._core_error_text(exc))
            return
        self.audit.record(
            "core.backup.policy.run",
            f"Вручную запущен автоматический цикл {job['id']}",
        )
        self.refresh_core()

    def verify_backup(self, job_id: str, target_root_id: str) -> None:
        response = QMessageBox.question(
            self,
            "Проверить снимок восстановлением?",
            "Core прочитает базу и каждый объект снимка, временно скопирует данные на "
            "выбранный основной диск, проверит SHA-256 и удалит только тестовые файлы. "
            "Рабочие метаданные и пользовательские файлы не изменяются.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            verification = self.core_client.verify_backup(job_id, target_root_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Проверка не запущена", self._core_error_text(exc))
            return
        self.audit.record(
            "core.backup.verification.started",
            f"Запущено пробное восстановление {verification['id']}",
        )
        self.refresh_core()

    def cancel_backup_verification(self, verification_id: str) -> None:
        try:
            self.core_client.cancel_backup_verification(verification_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Проверка не остановлена", self._core_error_text(exc))
            return
        self.refresh_core()

    def start_restore(self, backup_job_id: str, target_root_id: str) -> None:
        response = QMessageBox.question(
            self,
            "Восстановить повреждённые объекты?",
            "Core заново проверит объекты из выбранного снимка по размеру и SHA-256. "
            "Он восстановит только отсутствующие или повреждённые данные, которые всё ещё "
            "соответствуют снимку. Исправные и более новые версии файлов не перезаписываются.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            job = self.core_client.create_restore(backup_job_id, target_root_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Восстановление не запущено", self._core_error_text(exc))
            return
        self.audit.record(
            "core.restore.started",
            f"Запущено восстановление снимка {backup_job_id} на {target_root_id}; "
            f"задание {job['id']}",
        )
        self.refresh_core()

    def resume_restore(self, job_id: str) -> None:
        try:
            self.core_client.resume_restore(job_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Восстановление не продолжено", self._core_error_text(exc))
            return
        self.refresh_core()

    def cancel_restore(self, job_id: str) -> None:
        response = QMessageBox.question(
            self,
            "Остановить восстановление?",
            "Уже проверенные и восстановленные объекты останутся на месте. Задание можно "
            "будет повторить позже.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            self.core_client.cancel_restore(job_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Восстановление не остановлено", self._core_error_text(exc))
            return
        self.refresh_core()

    def enter_read_only_mode(self) -> None:
        response = QMessageBox.warning(
            self,
            "Включить аварийный режим?",
            "Новые загрузки, удаления, подключения устройств и фоновые задания будут "
            "остановлены. Скачивание файлов, диагностика и проверяемое восстановление "
            "останутся доступны.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        reason, accepted = QInputDialog.getText(
            self,
            "Причина аварийного режима",
            "Коротко укажите причину (она попадёт в журнал):",
        )
        if not accepted:
            return
        try:
            result = self.core_client.set_server_mode(
                "read_only",
                reason.strip() or "Включено оператором через Server Manager",
                confirmed=True,
            )
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Режим не включён", self._core_error_text(exc))
            return
        self.audit.record(
            "core.server.read_only",
            f"Включён аварийный режим; остановлено заданий {result.get('cancelled_jobs', 0)}",
            "warning",
        )
        self.refresh_core()

    def leave_read_only_mode(self) -> None:
        response = QMessageBox.question(
            self,
            "Вернуть обычный режим?",
            "Загрузка, удаление и новые подключения снова станут доступны. Убедитесь, "
            "что причина аварийного режима устранена.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            self.core_client.set_server_mode("normal", "Аварийный режим отключён оператором")
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Режим не изменён", self._core_error_text(exc))
            return
        self.audit.record("core.server.normal", "Сервер возвращён в обычный режим")
        self.refresh_core()

    def reconcile_mirror(self, root_id: str) -> None:
        response = QMessageBox.question(
            self,
            "Проверить зеркало?",
            "Core сверит каждую актуальную реплику по размеру и SHA-256. Отсутствующие или "
            "повреждённые копии будут созданы заново; основные файлы не изменятся.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            job = self.core_client.reconcile_mirror(root_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Проверка не запущена", self._core_error_text(exc))
            return
        self.audit.record(
            "core.mirror.reconcile.started",
            f"Запущена проверка зеркала {root_id}; задание {job['id']}",
        )
        self.refresh_core()

    def resume_mirror_job(self, job_id: str) -> None:
        try:
            self.core_client.resume_mirror_job(job_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Проверка не продолжена", self._core_error_text(exc))
            return
        self.refresh_core()

    def cancel_mirror_job(self, job_id: str) -> None:
        response = QMessageBox.question(
            self,
            "Остановить проверку зеркала?",
            "Уже проверенные и восстановленные реплики останутся на месте. Проверку можно "
            "запустить снова позже.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            self.core_client.cancel_mirror_job(job_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Проверка не остановлена", self._core_error_text(exc))
            return
        self.refresh_core()

    def start_diagnostic_scan(self, kind: str) -> None:
        if kind == "full":
            response = QMessageBox.question(
                self,
                "Запустить полную проверку?",
                "Core прочитает все управляемые объекты и пересчитает SHA-256. Это безопасно, "
                "но на большом хранилище создаст заметную нагрузку на диски.",
            )
            if response != QMessageBox.StandardButton.Yes:
                return
        try:
            scan = self.core_client.start_diagnostic_scan(kind)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Проверка не запущена", self._core_error_text(exc))
            return
        self.audit.record(
            "core.diagnostics.started",
            f"Запущена {'полная' if kind == 'full' else 'быстрая'} проверка; {scan['id']}",
        )
        QTimer.singleShot(800, self.refresh_core)

    def remediate_diagnostic_incident(self, incident_id: str, action: str) -> None:
        confirmed = False
        if action == "enter_read_only":
            response = QMessageBox.warning(
                self,
                "Защитить сервер режимом только чтения?",
                "Новые загрузки, подключения и фоновые задания будут остановлены. "
                "Скачивание и диагностика останутся доступны.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if response != QMessageBox.StandardButton.Yes:
                return
            confirmed = True
        elif action == "cleanup_expired_uploads":
            response = QMessageBox.question(
                self,
                "Очистить просроченные загрузки?",
                "Core удалит только временные части уже просроченных сессий. "
                "Готовые файлы не изменятся.",
            )
            if response != QMessageBox.StandardButton.Yes:
                return
        try:
            self.core_client.remediate_diagnostic_incident(
                incident_id,
                action,
                confirmed=confirmed,
            )
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Действие не выполнено", self._core_error_text(exc))
            return
        QTimer.singleShot(800 if action == "recheck" else 0, self.refresh_core)

    def create_automation_rule(self, values: dict) -> None:
        if not str(values.get("name", "")).strip():
            QMessageBox.warning(self, "Нет названия", "Введите понятное название правила.")
            return
        payload = dict(values)
        if payload.get("action_type") == "read_only":
            response = QMessageBox.warning(
                self,
                "Разрешить автоматический режим только чтения?",
                "Это правило сможет автоматически остановить новые записи и фоновые задания. "
                "Действие разрешено только для критического инцидента и попадёт в аудит.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if response != QMessageBox.StandardButton.Yes:
                return
            payload["confirmed"] = True
        try:
            self.core_client.create_automation_rule(payload)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Правило не создано", self._core_error_text(exc))
            return
        if self.settings_page.automation_rule_name is not None:
            self.settings_page.automation_rule_name.clear()
        self.refresh_core()

    def update_automation_rule(self, rule_id: str, values: dict) -> None:
        payload = dict(values)
        if payload.get("action_type") == "read_only" and payload.get("enabled"):
            response = QMessageBox.warning(
                self,
                "Включить защитное правило?",
                "При критическом инциденте Core автоматически перейдёт в режим только чтения.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if response != QMessageBox.StandardButton.Yes:
                return
            payload["confirmed"] = True
        try:
            self.core_client.update_automation_rule(rule_id, payload)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Правило не изменено", self._core_error_text(exc))
            return
        self.refresh_core()

    def delete_automation_rule(self, rule_id: str) -> None:
        response = QMessageBox.question(
            self,
            "Удалить правило?",
            "История запусков этого пользовательского правила также будет удалена.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            self.core_client.delete_automation_rule(rule_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Правило не удалено", self._core_error_text(exc))
            return
        self.refresh_core()

    def evaluate_automation(self) -> None:
        response = QMessageBox.question(
            self,
            "Выполнить совпавшие правила?",
            "Core повторно проверит все условия и сразу запустит готовые действия. "
            "Резервирование, полная диагностика и восстановление зеркала могут занять время.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            result = self.core_client.evaluate_automation()
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Правила не проверены", self._core_error_text(exc))
            return
        self.refresh_core()
        QMessageBox.information(
            self,
            "Проверка завершена",
            f"Сработало правил: {result.get('matched_rules', 0)}.",
        )

    def preview_automation(self) -> None:
        try:
            result = self.core_client.preview_automation()
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Условия не проверены", self._core_error_text(exc))
            return
        self.settings_page.show_automation_preview(result)

    def preview_automation_rule(self, rule_id: str) -> None:
        try:
            result = self.core_client.preview_automation_rule(rule_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Условие не проверено", self._core_error_text(exc))
            return
        rule_name = next(
            (
                str(item.get("name", "Правило"))
                for item in (self.core_automation.get("rules") or [])
                if item.get("id") == rule_id
            ),
            "Правило",
        )
        self.settings_page.show_automation_preview(result, rule_name=rule_name)

    def update_automation_settings(self, values: dict) -> None:
        try:
            self.core_client.update_automation_settings(values)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Режим не сохранён", self._core_error_text(exc))
            return
        self.refresh_core()

    def acknowledge_notification(self, notification_id: str) -> None:
        try:
            self.core_client.acknowledge_notification(notification_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Уведомление не закрыто", self._core_error_text(exc))
            return
        self.refresh_core()

    def save_control_settings(self, values: dict) -> None:
        payload = dict(values)
        current_power = self.core_control.get("settings", {}).get("power", {})
        enabling_system_sleep = (
            values.get("power", {}).get("allow_os_sleep") is True
            and current_power.get("allow_os_sleep") is not True
        )
        enabling_system_shutdown = (
            values.get("power", {}).get("allow_os_shutdown") is True
            and current_power.get("allow_os_shutdown") is not True
        )
        if enabling_system_sleep or enabling_system_shutdown:
            action_text = (
                "сон и аварийное выключение"
                if enabling_system_sleep and enabling_system_shutdown
                else "аварийное выключение"
                if enabling_system_shutdown
                else "системный сон"
            )
            response = QMessageBox.warning(
                self,
                f"Разрешить {action_text}?",
                "Core сможет выполнить выбранное системное действие только при отсутствии "
                "активных передач. Аварийное выключение дополнительно требует работы от "
                "батареи/ИБП и часовой задержки. Пробуждение требует настроенного Wake-on-LAN.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if response != QMessageBox.StandardButton.Yes:
                return
            payload["confirmed"] = True
        try:
            saved = self.core_client.update_control_settings(payload)
        except (CoreApiError, CoreUnavailable, ValueError) as exc:
            QMessageBox.warning(self, "Настройки Idea 4 не сохранены", self._core_error_text(exc))
            return
        self.core_control["settings"] = saved
        self.control_page.mark_settings_saved()
        self._apply_interface_mode(str(saved.get("interface_mode", "detailed")))
        self.refresh_core()

    def apply_system_preset(self, preset_id: str) -> None:
        try:
            self.core_client.apply_system_preset(preset_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Профиль не применён", self._core_error_text(exc))
            return
        self.refresh_core()

    def install_automation_template(self, template_id: str) -> None:
        try:
            created = self.core_client.install_automation_template(template_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Автоматизация не добавлена", self._core_error_text(exc))
            return
        QMessageBox.information(
            self,
            "Автоматизация добавлена",
            f"Правило «{created['rule']['name']}» включено и сохранено в Core.",
        )
        self.refresh_core()

    def create_control_report(self, values: dict) -> None:
        try:
            self.core_client.create_report_schedule(values)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Расписание не создано", self._core_error_text(exc))
            return
        self.refresh_core()

    def create_sandbox_cell(self, values: dict) -> None:
        try:
            self.core_client.create_sandbox_cell(values)
        except (CoreApiError, CoreUnavailable, ValueError) as exc:
            QMessageBox.warning(self, "Ячейка не создана", self._core_error_text(exc))
            return
        self.refresh_core()

    def run_sandbox_cell(self, cell_id: str) -> None:
        try:
            result = self.core_client.run_sandbox_cell(cell_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Ячейка не запущена", self._core_error_text(exc))
            return
        self.refresh_core()
        QMessageBox.information(
            self,
            "Запуск завершён",
            f"Статус: {result.get('status')}\n\n{str(result.get('last_result', ''))[-1200:]}",
        )

    def install_docker_desktop(self) -> None:
        response = QMessageBox.warning(
            self,
            "Установить Docker Desktop?",
            "Менеджер скачает Docker Desktop с официального сайта и установит его для всех "
            "пользователей Windows с WSL 2 и Linux-контейнерами. Нажимая «Да», вы "
            "подтверждаете установку и принятие Docker Subscription Service Agreement.\n\n"
            "Для личного использования и небольших компаний Docker Desktop обычно бесплатен; "
            "для крупных организаций может требоваться платная подписка.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            self.core_client.install_docker_desktop()
        except (CoreApiError, CoreUnavailable, ValueError) as exc:
            QMessageBox.warning(self, "Docker не устанавливается", self._core_error_text(exc))
            return
        QMessageBox.information(
            self,
            "Установка Docker началась",
            "Загрузка и установка идут в фоне. Статус виден во вкладке «Docker и SSH». "
            "После завершения откройте Docker Desktop один раз из меню Пуск.",
        )
        self.refresh_core()

    def enable_windows_ssh(self, values: dict) -> None:
        if not values.get("username") or not values.get("public_key"):
            QMessageBox.warning(
                self,
                "Не хватает данных",
                "Укажите локального администратора Windows и вставьте публичный SSH-ключ.",
            )
            return
        response = QMessageBox.warning(
            self,
            "Открыть SSH-доступ?",
            f"Будет установлен OpenSSH Server и открыт TCP-порт {values.get('port')} только "
            "для частной сети. Войти сможет только указанный Windows-пользователь и только "
            "по ключу; вход по паролю будет отключён.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            self.core_client.enable_windows_ssh(values)
        except (CoreApiError, CoreUnavailable, ValueError) as exc:
            QMessageBox.warning(self, "SSH не включается", self._core_error_text(exc))
            return
        QMessageBox.information(
            self,
            "Настройка SSH началась",
            "OpenSSH устанавливается и проверяет конфигурацию в фоне. Обновляйте статус "
            "во вкладке «Docker и SSH».",
        )
        self.refresh_core()

    def disable_windows_ssh(self) -> None:
        response = QMessageBox.warning(
            self,
            "Отключить SSH?",
            "Служба OpenSSH будет остановлена и отключена, а созданное Cloud Storage правило "
            "брандмауэра удалено. Ключ и резервная копия конфигурации сохранятся.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            self.core_client.disable_windows_ssh()
        except (CoreApiError, CoreUnavailable, ValueError) as exc:
            QMessageBox.warning(self, "SSH не отключён", self._core_error_text(exc))
            return
        QMessageBox.information(self, "SSH отключается", "Операция выполняется в фоне.")
        self.refresh_core()

    def test_integration(self, provider_id: str) -> None:
        try:
            self.core_client.test_integration(provider_id)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Интеграция не отвечает", self._core_error_text(exc))
            return
        QMessageBox.information(
            self,
            "Интеграция работает",
            f"Встроенный провайдер {provider_id} принял тестовое уведомление.",
        )

    def send_wake_on_lan(self, mac_address: str, broadcast: str) -> None:
        if not mac_address:
            QMessageBox.warning(self, "MAC не указан", "Введите MAC-адрес сетевой карты сервера.")
            return
        try:
            result = self.core_client.wake_on_lan(mac_address, broadcast or "255.255.255.255")
        except (CoreApiError, CoreUnavailable, ValueError) as exc:
            QMessageBox.warning(self, "Wake-on-LAN не отправлен", self._core_error_text(exc))
            return
        QMessageBox.information(
            self,
            "Wake-on-LAN отправлен",
            f"Magic packet отправлен на {result.get('mac_address')} через {result.get('broadcast')}.",
        )

    def restart_tunnel(self, provider_id: str) -> None:
        try:
            status = self.core_client.restart_tunnel(provider_id)
        except (CoreApiError, CoreUnavailable, ValueError) as exc:
            QMessageBox.warning(
                self,
                "Туннель не перезапущен",
                self._core_error_text(exc),
            )
            return
        self.audit.record(
            "core.tunnel.restarted",
            f"Перезапущен встроенный провайдер {provider_id}",
        )
        self.refresh_core()
        state = str(status.get("state", "starting"))
        QMessageBox.information(
            self,
            "Команда отправлена",
            f"Провайдер {provider_id} перезапущен. Текущее состояние: {state}.",
        )

    def install_tunnel(self, provider_id: str) -> None:
        try:
            self.core_client.install_tunnel(provider_id)
        except (CoreApiError, CoreUnavailable, ValueError) as exc:
            QMessageBox.warning(self, "Установка не запущена", self._core_error_text(exc))
            return
        self.audit.record("core.tunnel.install", f"Запущена установка {provider_id}")
        self.refresh_core()
        QMessageBox.information(
            self,
            "Установка запущена",
            "Core скачает официальный cloudflared, сверит SHA-256 и поместит программу "
            "в собственную закрытую папку сервера. Дождитесь статуса «Установлен».",
        )

    def delete_user_access(self, user_id: str) -> None:
        user = next((item for item in self.core_users if str(item.get("id")) == user_id), None)
        if user is None:
            return
        response = QMessageBox.question(
            self,
            "Удалить доступ пользователя?",
            "Вход будет отключён, а активные устройства перестанут работать. Файлы и история "
            "сохранятся, поэтому доступ можно вернуть позже.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        values = {
            "display_name": str(user.get("display_name") or user.get("username") or "Пользователь"),
            "email": str(user.get("email") or ""),
            "quota_gib": max(1, round(int(user.get("quota_bytes") or 1024**3) / 1024**3)),
            "role": str(user.get("role") or "member"),
            "enabled": False,
        }
        try:
            self.core_client.update_user(user_id, values)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Пользователь не отключён", self._core_error_text(exc))
            return
        self.audit.record(
            "core.user.deleted",
            f"Отключён доступ пользователя {values['display_name']}; данные сохранены",
            "warning",
        )
        self.refresh_core()

    def enable_tunnel(self, provider_id: str) -> None:
        if getattr(self, "_tunnel_enable_task", None) is not None:
            return
        cloudflare = provider_id == "cloudflare"
        public_url = ""
        if cloudflare:
            setup = QMessageBox(self)
            setup.setWindowTitle("Подключить Cloudflare")
            setup.setIcon(QMessageBox.Icon.Information)
            setup.setText(
                "Cloud Storage уже установит и запустит cloudflared сам. В Cloudflare нужно "
                "только создать Tunnel, добавить публичный hostname и скопировать tunnel token."
            )
            open_dashboard = setup.addButton(
                "Открыть Cloudflare", QMessageBox.ButtonRole.ActionRole
            )
            have_token = setup.addButton("Токен уже есть", QMessageBox.ButtonRole.AcceptRole)
            setup.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
            setup.exec()
            if setup.clickedButton() is open_dashboard:
                QDesktopServices.openUrl(QUrl("https://one.dash.cloudflare.com/"))
            elif setup.clickedButton() is not have_token:
                return
            public_url, accepted = QInputDialog.getText(
                self,
                "Публичный адрес сайта",
                "Введите HTTPS-адрес hostname, созданного в Cloudflare\n"
                "(например https://files.example.com):",
                QLineEdit.EchoMode.Normal,
                self.settings.cloudflare_public_url,
            )
            public_url = public_url.strip().rstrip("/")
            if not accepted or not public_url:
                return
        token, accepted = QInputDialog.getText(
            self,
            "Добавить токен Cloudflare" if cloudflare else "Подключить аккаунт zrok2",
            (
                "Вставьте tunnel token из Cloudflare Zero Trust. Он будет сохранён в закрытом "
                "файле Core и не появится в журнале или коде подключения:"
                if cloudflare
                else "Вставьте enable-токен аккаунта zrok2:"
            ),
            QLineEdit.EchoMode.Password,
        )
        if not accepted or not token.strip():
            return
        self._pending_cloudflare_public_url = public_url
        task = _TunnelEnableTask(self.core_client, provider_id, token.strip())
        task.signals.completed.connect(self._tunnel_enable_complete)
        self._tunnel_enable_task = task
        QThreadPool.globalInstance().start(task)

    def _tunnel_enable_complete(self, provider_id: str, error: str) -> None:
        self._tunnel_enable_task = None
        self.refresh_core()
        if error:
            QMessageBox.warning(self, "Аккаунт не подключён", error)
            return
        if provider_id == "cloudflare":
            public_url = str(getattr(self, "_pending_cloudflare_public_url", ""))
            self.settings_page.zrok_share_name.setText(public_url)
            self.settings_page.zrok_enabled.setChecked(True)
            self.settings_page.remote_pairing_enabled.setChecked(True)
            self.save_general_settings(self.settings_page._settings_payload())
        self.audit.record("core.tunnel.enabled", f"Подключён аккаунт {provider_id}")
        self.refresh_core()
        QMessageBox.information(
            self,
            "Аккаунт подключён",
            (
                "Cloudflare Tunnel включён. Core перезапустится и проверит сайт через интернет."
                if provider_id == "cloudflare"
                else "Профиль zrok2 сохранён в каталоге Core."
            ),
        )

    def select_pairing_user(self, user_id: str) -> None:
        self._pairing_user_id = user_id
        self._refresh_pages()

    def archive_space(self, space_id: str, archived: bool) -> None:
        space = next((item for item in self.core_spaces if item.get("id") == space_id), None)
        if space is None:
            return
        if archived:
            answer = QMessageBox.question(
                self,
                "Удалить виртуальный диск из списка?",
                f"«{space.get('name', '')}» будет отключён у всех пользователей и перемещён "
                "в архив. Общие ссылки будут отозваны. Файлы сохранятся на сервере; "
                "диск можно восстановить кнопкой «Архив». Физический накопитель не удаляется.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            self.core_client.archive_space(space_id, archived)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Диск не изменён", self._core_error_text(exc))
            return
        self.refresh_core()

    def export_support_bundle(self) -> None:
        if not self.core_health:
            self.statusBar().showMessage("Хранилище пока недоступно. Повторите чуть позже.", 6000)
            return
        suggested = (
            Path.home()
            / "Documents"
            / (f"CloudStorage-support-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip")
        )
        selected, _ = QFileDialog.getSaveFileName(
            self,
            "Сохранить обезличенный пакет поддержки",
            str(suggested),
            "ZIP-архив (*.zip)",
        )
        if not selected:
            return
        destination = Path(selected)
        if destination.suffix.casefold() != ".zip":
            destination = destination.with_suffix(".zip")
        try:
            bundle = self.core_client.download_support_bundle(destination)
        except (CoreApiError, CoreUnavailable, OSError) as exc:
            QMessageBox.warning(
                self,
                "Пакет не сохранён",
                self._core_error_text(exc),
            )
            return
        self.audit.record(
            "core.support_bundle.saved",
            f"Сохранён обезличенный пакет поддержки ({bundle['size_bytes']} байт)",
        )
        QMessageBox.information(
            self,
            "Пакет поддержки сохранён",
            f"Файл: {bundle['path']}\nSHA-256: {bundle['sha256']}",
        )

    def open_logs_directory(self) -> None:
        directory = self.audit.path.parent
        directory.mkdir(parents=True, exist_ok=True)
        self.audit.record("manager.logs.opened", "Открыта папка журналов Server Manager")
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    @staticmethod
    def _core_error_text(error: Exception) -> str:
        if isinstance(error, CoreApiError):
            return error.detail
        return str(error)

    def _sync_storage_roots(self, show_errors: bool = False) -> None:
        if not self.core_health:
            return
        roots: list[dict] = []
        eligible_roles = {
            DiskRole.SHARED,
            DiskRole.PERSONAL,
            DiskRole.SHARED_FOLDERS,
            DiskRole.OVERFLOW,
            DiskRole.BACKUP,
            DiskRole.MIRROR,
            DiskRole.ARCHIVE,
            DiskRole.TEMPORARY,
        }
        for disk in self.disks:
            config = self.settings.configuration_for(disk.id)
            if (
                not disk.available
                or config.role not in eligible_roles
                or config.mode == DiskMode.DISCONNECTED
            ):
                continue
            directory_name = (
                "CloudStorageData" if disk.mountpoint.endswith("\\") else ".cloud-storage-data"
            )
            roots.append(
                {
                    "disk_id": disk.id,
                    "path": str(Path(disk.mountpoint) / directory_name),
                    "priority": config.write_priority,
                    "max_fill_percent": config.max_fill_percent,
                    "min_free_gib": config.min_free_gib,
                    "write_enabled": (config.mode == DiskMode.ACTIVE and not config.read_only),
                    "purpose": (
                        "backup"
                        if config.role == DiskRole.BACKUP
                        else "mirror"
                        if config.role == DiskRole.MIRROR
                        else "primary"
                    ),
                }
            )
        try:
            self.core_storage_roots = self.core_client.sync_storage_roots(roots)
            cache_candidates = []
            for disk in self.disks:
                config = self.settings.configuration_for(disk.id)
                if (
                    disk.available
                    and config.role == DiskRole.CACHE
                    and config.mode == DiskMode.ACTIVE
                    and not config.read_only
                ):
                    directory_name = (
                        "CloudStorageCache"
                        if disk.mountpoint.endswith("\\")
                        else ".cloud-storage-cache"
                    )
                    cache_candidates.append(
                        (
                            config.write_priority,
                            str(Path(disk.mountpoint) / directory_name),
                        )
                    )
            cache_candidates.sort(reverse=True)
            self.core_client.update_transfer_settings(
                staging_enabled=bool(cache_candidates),
                staging_path=cache_candidates[0][1] if cache_candidates else "",
            )
        except (CoreApiError, CoreUnavailable, OSError) as exc:
            self.audit.record(
                "core.storage.sync.failed",
                f"Не удалось применить диски к ядру: {self._core_error_text(exc)}",
                "warning",
            )
            if show_errors:
                QMessageBox.warning(
                    self,
                    "Хранилище не применено",
                    self._core_error_text(exc),
                )

    def open_setup(self) -> None:
        available = sorted(
            (item for item in self.disks if item.available), key=lambda item: item.is_system
        )
        if not available:
            QMessageBox.information(
                self,
                "Нет доступных дисков",
                "Подключите накопитель и нажмите «Обновить». Настройку можно выполнить позднее.",
            )
            return
        dialog = SetupDialog(available, self.settings, self)
        if dialog.exec():
            configured = dialog.apply_to(self.settings)
            for disk in available:
                config = self.settings.configuration_for(disk.id)
                config.identity_mountpoint = disk.mountpoint
                config.identity_device = disk.device
                config.identity_serial = disk.serial or ""
            self.store.save(self.settings)
            self.audit.record(
                "setup.completed" if configured else "setup.deferred",
                "Первоначальная настройка сохранена"
                if configured
                else "Первоначальная настройка отложена",
            )
            self._setup_banner_hidden = False
            self._disk_reminder_hidden = False
            self._sync_storage_roots(show_errors=True)
            self._refresh_pages()
        else:
            self.hide_setup_reminder()

    def hide_setup_reminder(self) -> None:
        self._setup_banner_hidden = True
        self.settings.setup_reminded_later = True
        self.store.save(self.settings)
        self.audit.record("setup.deferred", "Первоначальная настройка отложена")
        self._refresh_pages()

    def hide_disk_reminder(self) -> None:
        self._disk_reminder_hidden = True
        self.audit.record("disk.setup.deferred", "Настройка новых дисков отложена")
        self._refresh_pages()

    def configure_first_unconfigured(self) -> None:
        disk = next(
            (
                item
                for item in self.disks
                if item.available
                and self.settings.configuration_for(item.id).role == DiskRole.UNCONFIGURED
            ),
            None,
        )
        if disk:
            self.open_disk(disk.id)

    def ignore_unconfigured(self) -> None:
        pending = [
            item
            for item in self.disks
            if item.available
            and self.settings.configuration_for(item.id).role == DiskRole.UNCONFIGURED
        ]
        if not pending:
            return
        response = QMessageBox.question(
            self,
            "Пока не использовать?",
            "Все ненастроенные накопители останутся видны, но менеджер не будет предлагать "
            "их настройку. Данные на дисках не изменятся.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        for disk in pending:
            self.settings.configuration_for(disk.id).role = DiskRole.UNUSED
            if disk.id not in self.settings.ignored_disk_ids:
                self.settings.ignored_disk_ids.append(disk.id)
        self.store.save(self.settings)
        self.audit.record("disk.ignored", f"Не используется накопителей: {len(pending)}")
        self._refresh_pages()

    def open_disk(self, disk_id: str) -> None:
        disk = next((item for item in self.disks if item.id == disk_id), None)
        if disk is None:
            return
        dialog = DiskDetailDialog(
            disk,
            self.settings.configuration_for(disk.id),
            users=self.core_users,
            spaces=self.core_spaces,
            storage_roots=self.core_storage_roots,
            parent=self,
        )
        dialog.configuration_saved.connect(self.save_disk_configuration)
        dialog.permissions_saved.connect(self.save_disk_permissions)
        dialog.refresh_requested.connect(self.refresh_disks)
        dialog.cleanup_requested.connect(self.cleanup_disk_temporary)
        dialog.check_requested.connect(self.check_disk_errors)
        dialog.optimize_requested.connect(self.optimize_disk)
        dialog.format_requested.connect(self.format_disk)
        dialog.remove_requested.connect(self.remove_disk)
        dialog.exec()

    def save_disk_permissions(
        self, disk_id: str, permissions: dict[str, dict[str, bool | None]]
    ) -> None:
        root_ids = {
            str(item.get("id") or "")
            for item in self.core_storage_roots
            if str(item.get("disk_id") or "") == disk_id
        }
        spaces = [
            item
            for item in self.core_spaces
            if item.get("kind") == "shared"
            and (
                str(item.get("primary_storage_root_id") or "") in root_ids
                or str(item.get("fallback_storage_root_id") or "") in root_ids
            )
        ]
        try:
            for space in spaces:
                space_id = str(space.get("id") or "")
                members = {
                    str(item.get("user_id") or ""): item.get("capabilities") or {}
                    for item in space.get("members") or []
                }
                for user_id, changes in permissions.items():
                    capabilities = {
                        name: bool((members.get(user_id) or {}).get(name))
                        for name in ("read", "upload", "modify", "delete", "share")
                    }
                    for capability, enabled in changes.items():
                        if enabled is not None:
                            capabilities[capability] = enabled
                    self.core_client.set_space_member(space_id, user_id, capabilities)
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Права не сохранены", self._core_error_text(exc))
            return
        self.audit.record(
            "disk.permissions.saved",
            f"Права диска применены: пространств {len(spaces)}, пользователей {len(permissions)}",
        )
        self.refresh_core()

    def _disk_by_id(self, disk_id: str) -> DiskSnapshot | None:
        return next((item for item in self.disks if item.id == disk_id), None)

    def run_disk_action(self, disk_id: str, action: str) -> None:
        disk = self._disk_by_id(disk_id)
        if disk is None:
            return
        if action == "open":
            if disk.available:
                QDesktopServices.openUrl(QUrl.fromLocalFile(disk.mountpoint))
            return
        handlers = {
            "check": self.check_disk_errors,
            "optimize": self.optimize_disk,
            "format": self.format_disk,
            "remove": self.remove_disk,
        }
        handler = handlers.get(action)
        if handler is not None:
            handler(disk_id)

    def check_disk_errors(self, disk_id: str) -> None:
        disk = self._disk_by_id(disk_id)
        if disk is None or not disk.available:
            return
        try:
            self.disk_service.start_error_check(disk)
        except (OSError, PermissionError, ValueError) as exc:
            QMessageBox.warning(self, "Проверка не запущена", str(exc))
            return
        self.audit.record("disk.check.started", f"Запущена проверка ошибок: {disk.mountpoint}")
        QMessageBox.information(
            self,
            "Проверка запущена",
            "Windows запросит права администратора и выполнит проверку тома без исправления данных.",
        )

    def optimize_disk(self, disk_id: str) -> None:
        disk = self._disk_by_id(disk_id)
        if disk is None or not disk.available:
            return
        try:
            self.disk_service.start_optimize(disk)
        except (OSError, PermissionError, ValueError) as exc:
            QMessageBox.warning(self, "Оптимизация не запущена", str(exc))
            return
        self.audit.record("disk.optimize.started", f"Запущена оптимизация: {disk.mountpoint}")
        QMessageBox.information(
            self,
            "Оптимизация запущена",
            "Windows самостоятельно выберет TRIM для SSD или оптимизацию для HDD.",
        )

    def format_disk(self, disk_id: str) -> None:
        disk = self._disk_by_id(disk_id)
        if disk is None or not disk.available:
            return
        config = self.settings.configuration_for(disk_id)
        if disk.is_system:
            QMessageBox.warning(self, "Операция запрещена", "Системный диск форматировать нельзя.")
            return
        if config.role not in {DiskRole.UNCONFIGURED, DiskRole.UNUSED}:
            QMessageBox.warning(
                self,
                "Сначала отключите диск от хранилища",
                "Выберите назначение «Пока не использовать», сохраните настройки и повторите.",
            )
            return
        response = QMessageBox.warning(
            self,
            "Все данные будут удалены",
            f"Форматирование {disk.mountpoint} безвозвратно удалит все данные на томе. Продолжить?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        confirmation, accepted = QInputDialog.getText(
            self,
            "Подтверждение форматирования",
            f"Введите FORMAT {disk.mountpoint[:2].upper()}",
        )
        if not accepted or confirmation.strip().upper() != f"FORMAT {disk.mountpoint[:2].upper()}":
            QMessageBox.information(self, "Отменено", "Контрольная строка не совпала.")
            return
        filesystem, accepted = QInputDialog.getItem(
            self,
            "Файловая система",
            "Выберите файловую систему:",
            ["NTFS", "exFAT"],
            0,
            False,
        )
        if not accepted:
            return
        try:
            self.disk_service.start_format(disk, filesystem=filesystem)
        except (OSError, PermissionError, ValueError) as exc:
            QMessageBox.warning(self, "Форматирование не запущено", str(exc))
            return
        self.audit.record(
            "disk.format.started",
            f"Подтверждено форматирование тома {disk.mountpoint} в {filesystem}",
            "warning",
        )
        QMessageBox.information(
            self,
            "Форматирование запущено",
            "Подтвердите запрос Windows. После завершения нажмите «Обновить данные».",
        )

    def remove_disk(self, disk_id: str) -> None:
        disk = self._disk_by_id(disk_id)
        if disk is None or disk.is_system:
            return
        root_ids = {
            str(item.get("id") or "")
            for item in self.core_storage_roots
            if str(item.get("disk_id") or "") == disk_id
        }
        assigned_spaces = [
            item
            for item in self.core_spaces
            if str(item.get("primary_storage_root_id") or "") in root_ids
            or str(item.get("fallback_storage_root_id") or "") in root_ids
        ]
        if assigned_spaces:
            QMessageBox.warning(
                self,
                "Диск используется",
                "Сначала переназначьте логические пространства: "
                + ", ".join(str(item.get("name") or "Пространство") for item in assigned_spaces),
            )
            return
        response = QMessageBox.question(
            self,
            "Удалить диск из Manager?",
            "Диск исчезнет из списка и будет отключён от Cloud Storage. "
            "Файлы и разделы на физическом диске не удаляются.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        self.settings.disk_configurations.pop(disk_id, None)
        self.settings.known_disk_ids = [
            item for item in self.settings.known_disk_ids if item != disk_id
        ]
        self.settings.ignored_disk_ids = [
            item for item in self.settings.ignored_disk_ids if item != disk_id
        ]
        if disk_id not in self.settings.removed_disk_ids:
            self.settings.removed_disk_ids.append(disk_id)
        self.store.save(self.settings)
        self.audit.record("disk.removed", f"Диск удалён из Manager: {disk.mountpoint}")
        self._sync_storage_roots(show_errors=True)
        self.refresh_disks()

    def cleanup_disk_temporary(self, disk_id: str) -> None:
        root = next(
            (item for item in self.core_storage_roots if str(item.get("disk_id") or "") == disk_id),
            None,
        )
        if root is None:
            QMessageBox.information(
                self,
                "Диск ещё не подключён к Core",
                "Сначала сохраните назначение диска, затем повторите очистку.",
            )
            return
        response = QMessageBox.question(
            self,
            "Очистить временные файлы?",
            "Будут удалены только просроченные сессии загрузки и неиспользуемые "
            "staging-файлы старше суток. Пользовательские файлы и корзина не удаляются.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            result = self.core_client.cleanup_storage_root(str(root["id"]))
        except (CoreApiError, CoreUnavailable) as exc:
            QMessageBox.warning(self, "Очистка не выполнена", self._core_error_text(exc))
            return
        QMessageBox.information(
            self,
            "Временные файлы очищены",
            f"Удалено файлов: {result.get('removed_files', 0)} · "
            f"освобождено: {result.get('removed_bytes', 0)} байт · "
            f"просроченных загрузок: {result.get('expired_sessions', 0)}.",
        )
        self.refresh_core()

    def save_disk_configuration(self, disk_id: str, configuration: DiskConfiguration) -> None:
        old = self.settings.configuration_for(disk_id)
        disk = next((item for item in self.disks if item.id == disk_id), None)
        if disk is not None:
            configuration = replace(
                configuration,
                identity_mountpoint=disk.mountpoint,
                identity_device=disk.device,
                identity_serial=disk.serial or "",
            )
        self.settings.disk_configurations[disk_id] = configuration
        if disk is not None:
            try:
                self.disk_service.apply_explorer_identity(disk, configuration)
            except (OSError, PermissionError) as exc:
                QMessageBox.warning(
                    self,
                    "Метка Проводника не применена",
                    f"Настройки диска сохранены, но Windows не применила метку: {exc}",
                )
        if disk_id in self.settings.ignored_disk_ids and configuration.role != DiskRole.UNUSED:
            self.settings.ignored_disk_ids.remove(disk_id)
        configured = [
            item
            for item in self.settings.disk_configurations.values()
            if item.role not in {DiskRole.UNCONFIGURED, DiskRole.UNUSED}
        ]
        self.settings.setup_complete = bool(configured)
        self.store.save(self.settings)
        detail = f"Настройки диска сохранены: {configuration.display_name or disk_id}"
        if old.role != configuration.role:
            detail += f"; назначение {old.role.value} → {configuration.role.value}"
        self.audit.record("disk.configuration.saved", detail)
        self._disk_reminder_hidden = False
        self._sync_storage_roots(show_errors=True)
        self._refresh_pages()

    def save_general_settings(self, values: dict) -> None:
        values = {
            "cloudflare_enabled": self.settings.cloudflare_enabled,
            "cloudflare_port": self.settings.cloudflare_port,
            "cloudflare_executable": self.settings.cloudflare_executable,
            "cloudflare_public_url": self.settings.cloudflare_public_url,
            **values,
        }
        if (
            len(
                {
                    self.core_client.config.port,
                    values["lan_port"],
                    values["remote_port"],
                    values["zrok_port"],
                    values["cloudflare_port"],
                }
            )
            != 5
        ):
            QMessageBox.warning(
                self,
                "Неверные сетевые порты",
                "Все локальные, LAN, удалённые и tunnel-порты должны различаться.",
            )
            return
        if values["remote_pairing_enabled"] and not (
            values["remote_enabled"] or values["cloudflare_enabled"]
        ):
            QMessageBox.warning(
                self,
                "Удалённый доступ выключен",
                "Сначала включите удалённый HTTPS-вход или zrok, затем разрешайте подключение по коду.",
            )
            return
        previous_config = self.core_client.config
        try:
            next_config = replace(
                previous_config,
                server_name=values["server_name"],
                lan_enabled=values["lan_enabled"],
                lan_port=values["lan_port"],
                remote_enabled=values["remote_enabled"],
                remote_port=values["remote_port"],
                remote_public_url=values["remote_public_url"],
                remote_pairing_enabled=values["remote_pairing_enabled"],
                zrok_enabled=values["zrok_enabled"],
                zrok_port=values["zrok_port"],
                zrok_executable=values["zrok_executable"],
                zrok_share_name=values["zrok_share_name"],
                cloudflare_enabled=values["cloudflare_enabled"],
                cloudflare_port=values["cloudflare_port"],
                cloudflare_executable=values["cloudflare_executable"],
                cloudflare_public_url=values["cloudflare_public_url"],
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Неверный удалённый адрес", str(exc))
            return
        if values["remote_enabled"] and not self.settings.remote_enabled:
            response = QMessageBox.question(
                self,
                "Включить внешний HTTPS-вход?",
                "Будет открыт отдельный порт только для клиентских файловых функций. "
                "Административный API останется локальным. Cloud Storage не меняет роутер и firewall "
                "автоматически: используйте VPN либо вручную настройте перенаправление порта. Продолжить?",
            )
            if response != QMessageBox.StandardButton.Yes:
                return
        if values["cloudflare_enabled"] and not self.settings.cloudflare_enabled:
            response = QMessageBox.question(
                self,
                "Включить интернет-доступ через Cloudflare?",
                "Core запустит cloudflared и опубликует только клиентский шлюз на 127.0.0.1. "
                "Первый вход выполняется единым пяти­минутным кодом, затем используется токен устройства. "
                "Для запуска нужны публичный hostname и tunnel token Cloudflare. Продолжить?",
            )
            if response != QMessageBox.StandardButton.Yes:
                return
        network_changed = next_config != previous_config
        core_was_running = self.core_health is not None
        if network_changed and core_was_running and not self._can_auto_update_server():
            self.statusBar().showMessage(
                "Сетевые настройки пока не применены. Дождитесь окончания передач "
                "и проверьте доступность хранилища.",
                10000,
            )
            return
        saved = replace(
            self.settings,
            **{
                name: values[name]
                for name in (
                    "server_name",
                    "notifications_enabled",
                    "refresh_interval_seconds",
                    "advanced_mode",
                    "lan_enabled",
                    "lan_port",
                    "remote_enabled",
                    "remote_port",
                    "remote_public_url",
                    "remote_pairing_enabled",
                    "zrok_enabled",
                    "zrok_port",
                    "zrok_executable",
                    "zrok_share_name",
                    "cloudflare_enabled",
                    "cloudflare_port",
                    "cloudflare_executable",
                    "cloudflare_public_url",
                )
            },
            disk_defaults=DiskConfiguration.from_dict(values["disk_defaults"]),
        )
        if network_changed:
            try:
                next_config.persist()
            except OSError as exc:
                self.audit.record("storage.settings.failed", str(exc), "warning")
                self.statusBar().showMessage(
                    "Не удалось записать сетевые настройки. Проверьте права доступа.",
                    10000,
                )
                return
        if network_changed and core_was_running:
            try:
                stopped = self.core_supervisor.stop()
                if not stopped:
                    raise CoreUnavailable("Сервер ещё завершает операции.")
            except (CoreApiError, CoreUnavailable, OSError) as exc:
                self.audit.record("storage.stop.failed", str(exc), "warning")
                try:
                    previous_config.persist()
                except OSError as recovery_error:
                    self.audit.record("storage.recovery.failed", str(recovery_error), "error")
                self.statusBar().showMessage(
                    "Сетевые настройки не применены. Проверьте состояние хранилища.",
                    10000,
                )
                return
            self.core_health = None
        if network_changed:
            new_client = CoreClient(next_config)
            new_supervisor = CoreSupervisor(new_client)
        try:
            if network_changed and core_was_running:
                self.core_health = new_supervisor.start()
            self.store.save(saved)
        except (CoreApiError, CoreUnavailable, OSError) as exc:
            self.audit.record("storage.settings.failed", str(exc), "warning")
            if network_changed:
                try:
                    previous_config.persist()
                    if core_was_running:
                        if not new_supervisor.stop():
                            raise CoreUnavailable("Сервер не завершил применение настроек.")
                        self.core_health = self.core_supervisor.start()
                except (CoreApiError, CoreUnavailable, OSError) as recovery_error:
                    self.core_health = None
                    self.audit.record("storage.recovery.failed", str(recovery_error), "error")
            message = (
                "Настройки не применены. Сервер работает с прежними настройками."
                if self.core_health
                else "Настройки не применены. Проверьте доступность сервера."
            )
            self.statusBar().showMessage(message, 10000)
            self._refresh_pages()
            return
        self.settings = saved
        if network_changed:
            self.core_client = new_client
            self.core_supervisor = new_supervisor
        self.settings_page.mark_settings_saved()
        self.audit.record("settings.saved", "Общие настройки Server Manager сохранены")
        self._reset_refresh_timer()
        self._refresh_pages()

    def save_advanced_mode(self, enabled: bool) -> None:
        if self.settings.advanced_mode == enabled:
            return
        self.settings.advanced_mode = enabled
        self.store.save(self.settings)
        self.audit.record(
            "settings.mode.changed",
            "Включён расширенный режим" if enabled else "Включён простой режим",
        )

    def _reset_refresh_timer(self) -> None:
        self.refresh_timer.setInterval(self.settings.refresh_interval_seconds * 1000)
        self.refresh_timer.start()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.store.save(self.settings)
        event.accept()
