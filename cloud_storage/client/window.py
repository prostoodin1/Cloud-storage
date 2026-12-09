from __future__ import annotations

import hashlib
import ipaddress
import json
import platform
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QHideEvent, QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from cloud_storage import __version__
from cloud_storage.client.api_client import (
    CertificateMismatch,
    ClientApi,
    ClientApiError,
    ClientConnectionError,
    TransferInterrupted,
)
from cloud_storage.client.directory_ui import (
    DirectoryDialog,
    fetch_public_servers,
    parse_invitation,
)
from cloud_storage.client.discovery import DiscoveredServer, discover_servers
from cloud_storage.client.drive import DriveManager, wait_for_drive
from cloud_storage.client.home import HomePage
from cloud_storage.client.integration import (
    autostart_enabled,
    integrate_file_manager,
    set_autostart,
)
from cloud_storage.client.offline import OfflineRecord, OfflineStore
from cloud_storage.client.settings import (
    AccountCredentialVault,
    ClientProfile,
    ClientSettingsStore,
    DeviceTokenVault,
    RemoteSessionVault,
    validate_server_url,
)
from cloud_storage.client.transfers import TransferRecord, TransferStore
from cloud_storage.google_oauth import authorize_google_identity
from cloud_storage.help.knowledge import KnowledgeBase
from cloud_storage.help.page import HelpPage
from cloud_storage.pairing import build_pairing_uri, parse_pairing_uri
from cloud_storage.retry import retry_delay
from cloud_storage.services.audit_log import AuditLog
from cloud_storage.ui.experience import (
    ActionButton,
    LinkPage,
    LivingSurface,
    ScrollPage,
    brand_mark,
    text,
)
from cloud_storage.ui.navigation import NavigationCapsule
from cloud_storage.ui.theme import create_app_icon
from cloud_storage.ui.update_page import UpdatePage
from cloud_storage.ui.widgets import (
    apply_context_tooltips,
    clear_layout,
    format_bytes,
    make_header,
)


class WorkerSignals(QObject):
    success = Signal(object)
    failure = Signal(str)
    progress = Signal(int, int)
    finished = Signal()


class BackgroundTask(QRunnable):
    def __init__(
        self,
        function: Callable[..., Any],
        *arguments: Any,
        with_progress: bool = False,
    ) -> None:
        super().__init__()
        self.function = function
        self.arguments = arguments
        self.with_progress = with_progress
        self.signals = WorkerSignals()

    def run(self) -> None:
        try:
            if self.with_progress:
                result = self.function(*self.arguments, progress=self.signals.progress.emit)
            else:
                result = self.function(*self.arguments)
            self.signals.success.emit(result)
        except (ClientApiError, ClientConnectionError, OSError, ValueError) as exc:
            self.signals.failure.emit(str(exc))
        except Exception as exc:  # UI worker boundary
            self.signals.failure.emit(f"Непредвиденная ошибка: {exc}")
        finally:
            self.signals.finished.emit()


class ClientWindow(QMainWindow):
    def __init__(
        self,
        store: ClientSettingsStore | None = None,
        *,
        smoke_test: bool = False,
        lifecycle_event: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self._lifecycle_event = lifecycle_event or (lambda message: None)
        self.store = store or ClientSettingsStore()
        self.profile: ClientProfile = self.store.load()
        self.vault = DeviceTokenVault(self.store.data_directory, self.profile.profile_id)
        self.session_vault = RemoteSessionVault(self.store.data_directory, self.profile.profile_id)
        self.account_vault = AccountCredentialVault(
            self.store.data_directory, self.profile.profile_id
        )
        self.knowledge = KnowledgeBase(self.store.data_directory / "knowledge.db")
        self.transfer_store = TransferStore(self.store.data_directory / "transfers.db")
        self.offline_store = OfflineStore(self.store.data_directory / "offline.db")
        self.drive_manager = DriveManager(self.store.data_directory)
        self.audit = AuditLog(self.store.data_directory / "logs")
        self.audit.record("client.started", f"Cloud Storage Client {__version__} запущен")
        self.transfer_store.recover_interrupted()
        self.token = self.vault.load()
        self.remote_session = self.session_vault.load()
        self.api: ClientApi | None = None
        self.spaces: list[dict[str, Any]] = []
        self.entries: list[dict[str, Any]] = []
        self.current_directory = ""
        self._entries_generation = 0
        self._entries_pending: tuple[str, str, str] | None = None
        self._workers: set[BackgroundTask] = set()
        self._active_transfer_ids: set[str] = set()
        self._transfer_widgets: dict[str, dict[str, QWidget]] = {}
        self._transfer_retry_after: dict[str, float] = {}
        self._transfer_retry_attempts: dict[str, int] = {}
        self._open_after_transfer_ids: set[str] = set()
        self._connection_check_running = False
        self._profile_checks_running: set[str] = set()
        self._profile_failures: dict[str, int] = {}
        self._profile_retry_after: dict[str, float] = {}
        self._profile_generation = 0
        self._offline_scan_running = False
        self._quit_requested = False
        self._shutdown_prepared = False
        self._tray_notice_shown = False
        self.tray_icon: QSystemTrayIcon | None = None

        self.setWindowTitle(f"Cloud Storage Client · {__version__}")
        self.setMinimumSize(1040, 700)
        self.resize(1320, 820)
        self._build_ui()
        apply_context_tooltips(self)
        if not smoke_test:
            self._setup_tray()
        self._load_profile()
        self.home_page.set_profiles(self.store.list_profiles())
        self._show_page(self.home_page)
        if not smoke_test:
            QTimer.singleShot(0, self.refresh_public_catalog)
        self._refresh_transfer_cards()
        self._render_offline_records(self.offline_store.list())

        self.reconnect_timer = QTimer(self)
        self.reconnect_timer.setInterval(3_000)
        self.reconnect_timer.timeout.connect(self.refresh_all_connections)
        if not smoke_test:
            self.reconnect_timer.start()
        self.transfer_timer = QTimer(self)
        self.transfer_timer.setInterval(500)
        self.transfer_timer.timeout.connect(self._transfer_tick)
        if not smoke_test:
            self.transfer_timer.start()
        self.drive_timer = QTimer(self)
        self.drive_timer.setInterval(5_000)
        self.drive_timer.timeout.connect(self._reconcile_drives)
        if not smoke_test:
            self.drive_timer.start()
            QTimer.singleShot(100, self.refresh_all_connections)
            QTimer.singleShot(250, self._reconcile_drives)

    def _build_ui(self) -> None:
        root = LivingSurface()
        root.setObjectName("AppRoot")
        self.setCentralWidget(root)
        root.setStyleSheet("""
            QWidget#AppRoot { background: transparent; }
            QLabel#BrandMark { color: #2d2415; background: #f2cf8b; border-radius: 10px; }
            QFrame[card="true"] { background: #151a21; border: 1px solid #303943;
                border-radius: 14px; }
            QPushButton[primary="true"]:enabled {
                color: #111318; background: #bdf46a; border-color: #bdf46a; }
            QPushButton[primary="true"]:enabled:hover { background: #cdf98f; }
            QTableWidget { alternate-background-color: #141a21;
                selection-background-color: #344150; selection-color: #f4f5f7; }
        """)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(20, 14, 20, 12)
        outer.setSpacing(12)
        mark_row = QHBoxLayout()
        mark = brand_mark()
        brand_box = QVBoxLayout()
        brand = QLabel("CLOUD STORAGE")
        brand.setObjectName("Brand")
        edition = QLabel(f"DESKTOP CLIENT · {__version__}")
        edition.setProperty("muted", True)
        edition.setStyleSheet("font-size: 10px;")
        brand_box.addWidget(brand)
        brand_box.addWidget(edition)
        mark_row.addWidget(mark)
        mark_row.addLayout(brand_box, 1)
        outer.addLayout(mark_row)

        self.stack = QStackedWidget()
        self.connection_page = self._make_connection_page()
        self.files_page = self._make_files_page()
        self.transfers_page = self._make_transfers_page()
        self.offline_page = self._make_offline_page()
        self.account_page = self._make_account_page()
        self.update_page = UpdatePage(
            "client",
            self.store.data_directory,
            can_auto_install=lambda: not self._active_transfer_ids and not self._workers,
        )
        self.update_page.status_changed.connect(self.statusBar().showMessage)
        self.help_page = HelpPage(self.knowledge, "client")
        self.help_page.open_logs_requested.connect(self.open_logs_directory)
        self.navigation = NavigationCapsule()
        self.nav_actions: list[QAction] = []
        for label, page in (
            ("Подключиться", self.connection_page),
            ("Мои файлы", self.files_page),
            ("Передачи", self.transfers_page),
            ("Офлайн", self.offline_page),
            ("Аккаунт", self.account_page),
            ("Обновления", self.update_page),
            ("Помощь", self.help_page),
        ):
            action = self.navigation.navigation_menu.addAction(label)
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False, target=page: self._show_page(target))
            self.nav_actions.append(action)
            self.stack.addWidget(page)
        self.home_page = HomePage()
        home_action = self.navigation.navigation_menu.addAction("Главная")
        home_action.setCheckable(True)
        home_action.triggered.connect(lambda: self._show_page(self.home_page))
        self.nav_actions.append(home_action)
        self.stack.addWidget(self.home_page)
        self.home_page.server_selected.connect(self.select_catalog_server)
        self.home_page.profile_selected.connect(self.open_saved_profile)
        self.home_page.website_requested.connect(self.open_signup_website)
        self.home_page.identity_requested.connect(self.login_identity)
        self.settings_home = LinkPage(
            "Настройки",
            "Аккаунт, выбранный сервер и приложение.",
            [
                (
                    "Аккаунт и безопасность",
                    "Email, пароль, защита входа и устройства.",
                    self.open_identity_account,
                ),
                (
                    "Показывать в Проводнике",
                    "Подключить выбранный сервер как диск Windows.",
                    self.open_drive_setup,
                ),
                (
                    "Выбрать сервер",
                    "Ваши доступные серверы в едином аккаунте.",
                    self.login_identity,
                ),
                (
                    "Перенести прежний аккаунт",
                    "Открыть старые файлы после подтверждения прежнего пароля.",
                    lambda: self.login_identity(migrate=True),
                ),
                (
                    "Дополнительно",
                    "Сохранённые подключения, прежний вход и обновления.",
                    self.open_advanced_settings,
                ),
            ],
        )
        self.stack.addWidget(self.settings_home)
        self.drive_page = ScrollPage()
        drive_layout = QVBoxLayout(self.drive_page.content)
        drive_layout.setContentsMargins(24, 18, 24, 24)
        drive_layout.addWidget(text("Показывать в Проводнике", "hero"))
        drive_layout.addWidget(self.drive_card)
        drive_layout.addWidget(
            ActionButton("Назад к настройкам", lambda: self._show_page(self.settings_home))
        )
        drive_layout.addStretch()
        self.stack.addWidget(self.drive_page)
        self.home_page.account_requested.connect(lambda: self._show_page(self.account_page))
        self.home_page.files_requested.connect(
            lambda: (
                self._show_page(self.files_page)
                if self.token
                else self._show_page(self.connection_page)
            )
        )
        self.home_page.drive_requested.connect(self.open_drive_setup)
        self.home_page.invitation_requested.connect(self.choose_network_server)
        self.home_page.refresh_requested.connect(self.refresh_public_catalog)
        self.nav_actions[0].setChecked(True)
        self.navigation.set_current_section(self.nav_actions[0].text())
        # Offline sync is intentionally parked in 0.10.0; keep the internal
        # page for migration compatibility without advertising a dead feature.
        self.nav_actions[3].setVisible(False)
        state_layout = QVBoxLayout()
        state_layout.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.sidebar_state = QLabel("НЕ ПОДКЛЮЧЕНО")
        self.sidebar_state.setStyleSheet("font-weight: 700; font-size: 11px; color: #949ca8;")
        self.sidebar_server = QLabel("Войдите, чтобы открыть файлы")
        self.sidebar_server.setWordWrap(True)
        self.sidebar_server.setTextFormat(Qt.TextFormat.PlainText)
        self.sidebar_server.setProperty("muted", True)
        state_layout.addWidget(self.sidebar_state)
        state_layout.addWidget(self.sidebar_server)
        mark_row.addLayout(state_layout)
        outer.addWidget(self.stack, 1)
        self.navigation.hide()
        nav = QHBoxLayout()
        self.primary_navigation = {}
        for title, target in [
            ("Файлы", self.files_page),
            ("Передачи", self.transfers_page),
            ("Настройки", self.settings_home),
        ]:
            button = ActionButton(
                title,
                lambda checked=False, page=target: self._show_page(
                    self.home_page if page is self.files_page and not self.token else page
                ),
            )
            button.setCheckable(True)
            button.setStyleSheet(
                "QPushButton:checked { color: #bdf46a; background: #263322; border-color: #bdf46a; }"
            )
            self.primary_navigation[target] = button
            nav.addWidget(button)
        outer.addLayout(nav)
        self.server_select_button = ActionButton("Выбрать сервер", self.login_identity)
        mark_row.addWidget(self.server_select_button)

    def _make_connection_page(self) -> QWidget:
        page = QWidget()
        page.setMinimumWidth(700)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(4, 4, 16, 24)
        layout.setSpacing(18)
        layout.addWidget(
            make_header(
                "Подключиться",
                "Выберите сервер по приглашению, затем войдите или создайте аккаунт. Подключение сохраняется.",
            )
        )

        state = QFrame()
        state.setProperty("accent", "blue")
        state_layout = QVBoxLayout(state)
        self.connection_title = QLabel("Клиент не подключён")
        self.connection_title.setStyleSheet("font-weight: 700; font-size: 18px;")
        self.connection_detail = QLabel(
            "Введите логин и пароль своего аккаунта. При следующем запуске клиент восстановит подключение."
        )
        self.connection_detail.setWordWrap(True)
        self.connection_detail.setProperty("muted", True)
        state_layout.addWidget(self.connection_title)
        state_layout.addWidget(self.connection_detail)
        layout.addWidget(state)

        form_card = QFrame()
        form_card.setProperty("card", True)
        card_layout = QVBoxLayout(form_card)
        card_layout.setContentsMargins(18, 18, 18, 18)
        mode_controls = QHBoxLayout()
        self.connection_mode_buttons: list[QPushButton] = []
        for index, label in enumerate(("1. Логин и пароль", "2. Ссылка", "3. QR-code")):
            button = QPushButton(label)
            button.setCheckable(True)
            button.clicked.connect(
                lambda _checked=False, page=index: self._set_connection_mode(page)
            )
            mode_controls.addWidget(button)
            button.setVisible(False)
            self.connection_mode_buttons.append(button)
        mode_controls.addStretch()
        self.choose_server_button = QPushButton("Выбрать сервер / открыть приглашение")
        self.choose_server_button.clicked.connect(self.choose_network_server)
        card_layout.addWidget(self.choose_server_button)
        self.owner_help_button = QPushButton("Я владелец — как запустить свой сервер?")
        self.owner_help_button.clicked.connect(self.show_owner_guide)
        card_layout.addWidget(self.owner_help_button)
        self.selected_server_label = QLabel(
            "Сначала выберите сервер или используйте сохранённый аккаунт."
        )
        self.selected_server_label.setWordWrap(True)
        card_layout.addWidget(self.selected_server_label)
        card_layout.addLayout(mode_controls)

        self.connection_modes = QStackedWidget()
        login_page = QWidget()
        login_form = QFormLayout(login_page)
        login_form.setVerticalSpacing(12)
        self.server_selector = QComboBox()
        self.server_selector.setMinimumWidth(280)
        self.server_selector.currentIndexChanged.connect(self.switch_server)
        profile_row = QHBoxLayout()
        profile_row.addWidget(self.server_selector, 1)
        self.add_server_button = QPushButton("Добавить сервер")
        self.add_server_button.clicked.connect(self.add_server)
        self.remove_server_button = QPushButton("Удалить сервер")
        self.remove_server_button.clicked.connect(self.remove_server)
        profile_row.addWidget(self.add_server_button)
        profile_row.addWidget(self.remove_server_button)
        self.connections_summary = QLabel("Подключений: 0")
        self.connections_summary.setProperty("muted", True)
        self.server_url = QLineEdit()
        self.server_url.setPlaceholderText("http://127.0.0.1:8765")
        self.server_url.setVisible(False)
        address_row = QHBoxLayout()
        address_row.addWidget(self.server_url, 1)
        self.discover_button = QPushButton("Найти в сети")
        self.discover_button.clicked.connect(self.discover_lan_servers)
        address_row.addWidget(self.discover_button)
        self.fingerprint = QLineEdit()
        self.fingerprint.setPlaceholderText("SHA-256 сертификата — для HTTPS")
        self.fingerprint.setVisible(False)
        self.server_code = QLineEdit()
        self.server_code.setVisible(False)
        self.username = QLineEdit()
        self.username.setPlaceholderText("Ваш логин или логин нового аккаунта")
        login_form.addRow("Сохранённые серверы", self.server_selector)
        login_form.addRow("Логин", self.username)
        self.connection_modes.addWidget(login_page)

        link_page = QWidget()
        link_form = QFormLayout(link_page)
        link_help = QLabel(
            "Код обновляется на сервере каждые пять минут и нужен только для первого подключения."
        )
        link_help.setWordWrap(True)
        link_help.setProperty("muted", True)
        self.pairing_code = QLineEdit()
        self.pairing_code.setPlaceholderText("A7K9-4Q2M-X8P3 или CS3.…")
        self.pairing_code.setMaxLength(4096)
        link_form.addRow(link_help)
        link_form.addRow("Код подключения", self.pairing_code)
        self.connection_modes.addWidget(link_page)

        qr_page = QWidget()
        qr_form = QFormLayout(qr_page)
        qr_help = QLabel(
            "На телефоне отсканируйте QR камерой Client. На ПК вставьте текст QR из буфера — это та же защищённая ссылка."
        )
        qr_help.setWordWrap(True)
        qr_help.setProperty("muted", True)
        self.qr_payload = QLineEdit()
        self.qr_payload.setPlaceholderText("Текст QR: cloudstorage://pair?…")
        self.qr_payload.setMaxLength(4096)
        qr_form.addRow(qr_help)
        qr_form.addRow("Данные QR", self.qr_payload)
        self.connection_modes.addWidget(qr_page)
        card_layout.addWidget(self.connection_modes)

        common_form = QFormLayout()
        common_form.setVerticalSpacing(12)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setPlaceholderText("Пароль")
        self.device_name = QLineEdit(platform.node() or "Мой компьютер")
        self.password_label = QLabel("Пароль")
        common_form.addRow(self.password_label, self.password)
        common_form.addRow("Название устройства", self.device_name)
        common_form.setRowVisible(self.device_name, False)
        card_layout.addLayout(common_form)
        enrollment_controls = QHBoxLayout()
        self.account_login_button = QPushButton("Войти")
        self.account_login_button.setProperty("primary", True)
        self.account_login_button.clicked.connect(self.login_new_device)
        self.google_login_button = QPushButton("Войти через Google")
        self.google_login_button.clicked.connect(self.login_google_device)
        self.connect_button = QPushButton("Подключиться по коду")
        self.connect_button.setProperty("primary", True)
        self.connect_button.clicked.connect(self.connect_selected_invitation)
        self.import_access_button = QPushButton("Импортировать файл входа")
        self.import_access_button.clicked.connect(self.import_access_file)
        enrollment_controls.addWidget(self.account_login_button)
        enrollment_controls.addWidget(self.google_login_button)
        enrollment_controls.addWidget(self.connect_button)
        enrollment_controls.addWidget(self.import_access_button)
        self.account_login_button.setVisible(False)
        self.google_login_button.setVisible(False)
        self.import_access_button.setVisible(False)
        enrollment_controls.addStretch()
        card_layout.addLayout(enrollment_controls)
        self.signup_code = QLineEdit()
        self.signup_code.setEchoMode(QLineEdit.EchoMode.Password)
        self.signup_code.setMaxLength(2048)
        self.signup_code.setPlaceholderText("Приглашение владельца: CSA1.… или CSJ1.…")
        self.signup_repeat = QLineEdit()
        self.signup_repeat.setEchoMode(QLineEdit.EchoMode.Password)
        self.signup_repeat.setPlaceholderText("Повторите пароль нового аккаунта")
        self.signup_button = QPushButton("Создать аккаунт по приглашению")
        self.signup_button.clicked.connect(self.register_new_account)
        self.signup_toggle = QPushButton("Нет аккаунта? Создать по приглашению")
        self.signup_toggle.clicked.connect(self.toggle_registration)
        card_layout.addWidget(self.signup_toggle)
        for widget in (self.signup_code, self.signup_repeat, self.signup_button):
            card_layout.addWidget(widget)
            widget.hide()
        self._set_connection_mode(0)
        controls = QHBoxLayout()
        self.status_button = QPushButton("Проверить подтверждение")
        self.status_button.clicked.connect(self.refresh_connection)
        self.remote_login_button = QPushButton("Войти через интернет")
        self.remote_login_button.clicked.connect(self.login_remote)
        self.forget_button = QPushButton("Забыть подключение")
        self.forget_button.clicked.connect(self.forget_connection)
        controls.addWidget(self.status_button)
        controls.addWidget(self.remote_login_button)
        controls.addWidget(self.forget_button)
        self.status_button.setVisible(False)
        self.remote_login_button.setVisible(False)
        controls.addStretch()
        card_layout.addLayout(controls)
        layout.addWidget(form_card)
        layout.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(content)
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        return page

    def _make_account_page(self) -> QWidget:
        page = QWidget()
        page.setMinimumWidth(700)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(4, 4, 16, 24)
        layout.setSpacing(18)
        layout.addWidget(
            make_header(
                "Мой аккаунт",
                "Логин и пароль принадлежат вам и могут быть изменены в любое время.",
            )
        )
        card = QFrame()
        card.setProperty("card", True)
        card_layout = QVBoxLayout(card)
        self.account_status = QLabel("Подключитесь к серверу, чтобы управлять аккаунтом.")
        self.account_status.setWordWrap(True)
        self.account_status.setProperty("muted", True)
        form = QFormLayout()
        self.account_username = QLineEdit()
        self.account_username.setPlaceholderText("Логин: 3–32 символа")
        self.account_current_password = QLineEdit()
        self.account_current_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.account_current_password.setPlaceholderText(
            "Введите текущий пароль для изменения данных"
        )
        self.account_new_password = QLineEdit()
        self.account_new_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.account_new_password.setPlaceholderText("Введите любой новый пароль")
        self.account_new_password.setEnabled(False)
        self.account_repeat_password = QLineEdit()
        self.account_repeat_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.account_repeat_password.setPlaceholderText("Повторите новый пароль")
        self.account_repeat_password.setEnabled(False)
        form.addRow("Логин", self.account_username)
        saved_password_row = QHBoxLayout()
        saved_password_row.addWidget(self.account_current_password, 1)
        self.account_copy_button = QPushButton("Копировать")
        self.account_copy_button.clicked.connect(self._copy_account_credentials)
        saved_password_row.addWidget(self.account_copy_button)
        self.account_copy_button.hide()
        form.addRow("Текущий пароль", saved_password_row)
        form.addRow("Новый пароль", self.account_new_password)
        form.addRow("Повтор нового пароля", self.account_repeat_password)
        controls = QHBoxLayout()
        self.account_refresh_button = QPushButton("Обновить данные")
        self.account_refresh_button.clicked.connect(self.refresh_account)
        self.account_new_password_button = QPushButton("Создать новый пароль")
        self.account_new_password_button.clicked.connect(self._begin_new_password)
        self.account_save_button = QPushButton("Сохранить логин и пароль")
        self.account_save_button.setProperty("primary", True)
        self.account_save_button.clicked.connect(self.save_account_credentials)
        controls.addWidget(self.account_refresh_button)
        controls.addWidget(self.account_new_password_button)
        controls.addWidget(self.account_save_button)
        self.identity_account_button = QPushButton("Открыть личный кабинет")
        self.identity_account_button.clicked.connect(self.open_identity_account)
        self.identity_account_button.hide()
        controls.addWidget(self.identity_account_button)
        controls.addStretch()
        help_text = QLabel(
            "Требование к паролю: любое непустое значение. Ограничений по сложности нет. "
            "Логин и пароль сохраняются на этом компьютере в защищённом хранилище Windows."
        )
        help_text.setWordWrap(True)
        self.account_help_text = help_text
        help_text.setProperty("muted", True)
        card_layout.addWidget(self.account_status)
        card_layout.addLayout(form)
        card_layout.addLayout(controls)
        card_layout.addWidget(help_text)
        layout.addWidget(card)
        layout.addStretch()
        return page

    def _set_connection_mode(self, index: int) -> None:
        if not hasattr(self, "connection_modes"):
            return
        safe_index = max(0, min(index, self.connection_modes.count() - 1))
        self.connection_modes.setCurrentIndex(safe_index)
        for button_index, button in enumerate(self.connection_mode_buttons):
            button.setChecked(button_index == safe_index)
            button.setProperty("primary", button_index == safe_index)
            button.style().unpolish(button)
            button.style().polish(button)
        if hasattr(self, "account_login_button"):
            self.account_login_button.setVisible(safe_index == 0)
            self.connect_button.setVisible(safe_index != 0)
            self.password_label.setVisible(safe_index == 0)
            self.password.setVisible(safe_index == 0)

    def connect_selected_invitation(self) -> None:
        if self.connection_modes.currentIndex() == 2:
            self.pairing_code.setText(self.qr_payload.text().strip())
        self.connect_device()

    def _make_files_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(4, 4, 16, 24)
        layout.setSpacing(14)
        layout.addWidget(make_header("Мои файлы", "Выберите пространство и откройте нужную папку."))
        toolbar = QHBoxLayout()
        self.space_selector = QComboBox()
        self.space_selector.setMinimumWidth(220)
        self.space_selector.currentIndexChanged.connect(self._space_changed)
        self.up_button = QPushButton("← Выше")
        self.up_button.clicked.connect(self.go_up)
        self.path_label = QLabel("/")
        self.path_label.setProperty("muted", True)
        refresh = QPushButton("Обновить")
        refresh.clicked.connect(self.refresh_entries)
        self.upload_button = QPushButton("Загрузить файл")
        self.upload_button.setProperty("primary", True)
        self.upload_button.clicked.connect(self.choose_upload)
        toolbar.addWidget(self.space_selector)
        toolbar.addWidget(self.up_button)
        toolbar.addWidget(self.path_label, 1)
        toolbar.addWidget(refresh)
        toolbar.addWidget(self.upload_button)
        layout.addLayout(toolbar)

        cache_row = QHBoxLayout()
        cache_row.addWidget(QLabel("Локальный кэш виртуальных дисков:"))
        self.cache_limit_selector = QSpinBox()
        self.cache_limit_selector.setRange(10, 30)
        self.cache_limit_selector.setSuffix(" ГБ")
        self.cache_limit_selector.setToolTip(
            "Файлы сначала сохраняются в локальный кэш, затем синхронизируются с сервером."
        )
        self.cache_limit_selector.editingFinished.connect(self._save_cache_limit)
        cache_row.addWidget(self.cache_limit_selector)
        cache_hint = QLabel("По умолчанию 10 ГБ; можно увеличить до 30 ГБ.")
        cache_hint.setProperty("muted", True)
        cache_row.addWidget(cache_hint)
        cache_row.addStretch()
        layout.addLayout(cache_row)

        self.files_table = QTableWidget(0, 5)
        self.files_table.setAlternatingRowColors(True)
        self.files_table.setHorizontalHeaderLabels(
            ["Имя", "Тип", "Размер", "Изменён", "Поделиться"]
        )
        self.files_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.files_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.files_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.files_table.verticalHeader().setVisible(False)
        self.files_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.files_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.ResizeToContents
        )
        self.files_table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.ResizeToContents
        )
        self.files_table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.ResizeToContents
        )
        self.files_table.horizontalHeader().setSectionResizeMode(
            4, QHeaderView.ResizeMode.ResizeToContents
        )
        self.files_table.doubleClicked.connect(self.open_selected)
        self.files_empty = QLabel(
            "Файлы появятся после подключения и выбора личного пространства. "
            "Если папка пуста, загрузите первый файл кнопкой выше."
        )
        self.files_empty.setWordWrap(True)
        self.files_empty.setProperty("emptyState", True)
        layout.addWidget(self.files_empty)
        layout.addWidget(self.files_table, 1)
        actions = QHBoxLayout()
        open_button = QPushButton("Открыть")
        open_button.clicked.connect(self.open_selected)
        cache_button = QPushButton("Скачать для офлайн-доступа")
        cache_button.clicked.connect(self.download_selected)
        self.delete_file_button = QPushButton("Удалить")
        self.delete_file_button.clicked.connect(self.delete_selected)
        self.share_file_button = QPushButton("Поделиться")
        self.share_file_button.clicked.connect(self.share_selected)
        actions.addWidget(open_button)
        actions.addWidget(cache_button)
        actions.addWidget(self.delete_file_button)
        actions.addWidget(self.share_file_button)
        actions.addStretch()
        layout.addLayout(actions)
        return page

    def _make_transfers_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(4, 4, 16, 24)
        layout.addWidget(
            make_header(
                "Передачи",
                "Очередь сохраняется и продолжает работу после обрыва или перезапуска.",
            )
        )
        toolbar = QHBoxLayout()
        self.transfer_summary = QLabel("Очередь пуста")
        self.transfer_summary.setProperty("muted", True)
        clear_finished = QPushButton("Очистить завершённые")
        clear_finished.clicked.connect(self._clear_finished_transfers)
        toolbar.addWidget(self.transfer_summary, 1)
        toolbar.addWidget(clear_finished)
        layout.addLayout(toolbar)
        self.transfer_rows = QVBoxLayout()
        layout.addLayout(self.transfer_rows)
        transfer_help = QLabel(
            "Здесь появятся загрузки и скачивания, включая прогресс, паузу и повтор после ошибки. "
            "Начните передачу во вкладке «Мои файлы» — очередь сохранится после перезапуска."
        )
        transfer_help.setWordWrap(True)
        transfer_help.setProperty("emptyState", True)
        layout.addWidget(transfer_help)
        layout.addStretch()
        return page

    def _make_offline_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(4, 4, 16, 24)
        layout.setSpacing(16)
        layout.addWidget(
            make_header(
                "Офлайн-доступ",
                "Локальные копии доступны без соединения; изменения сверяются по SHA-256.",
            )
        )
        card = QFrame()
        card.setProperty("card", True)
        card_layout = QVBoxLayout(card)
        title = QLabel("Каталог локального кэша")
        title.setStyleSheet("font-weight: 700; font-size: 17px;")
        self.cache_path = QLabel("—")
        self.cache_path.setProperty("muted", True)
        self.cache_path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        buttons = QHBoxLayout()
        choose = QPushButton("Изменить каталог")
        choose.clicked.connect(self.choose_cache_directory)
        open_cache = QPushButton("Открыть каталог")
        open_cache.clicked.connect(self.open_cache_directory)
        self.offline_refresh_button = QPushButton("Проверить изменения")
        self.offline_refresh_button.clicked.connect(self.refresh_offline_index)
        self.file_manager_button = QPushButton("Добавить в Проводник / файлы")
        self.file_manager_button.clicked.connect(self.integrate_offline_directory)
        buttons.addWidget(choose)
        buttons.addWidget(open_cache)
        buttons.addWidget(self.offline_refresh_button)
        buttons.addWidget(self.file_manager_button)
        buttons.addStretch()
        card_layout.addWidget(title)
        card_layout.addWidget(self.cache_path)
        card_layout.addLayout(buttons)
        system_options = QHBoxLayout()
        self.autostart_checkbox = QCheckBox("Запускать вместе с системой")
        self.autostart_checkbox.toggled.connect(self._autostart_toggled)
        self.close_to_tray_checkbox = QCheckBox("Сворачивать в трей при закрытии")
        self.close_to_tray_checkbox.toggled.connect(self._close_to_tray_toggled)
        self.auto_open_downloads_checkbox = QCheckBox("Открывать скачанные файлы автоматически")
        self.auto_open_downloads_checkbox.toggled.connect(self._auto_open_downloads_toggled)
        system_options.addWidget(self.autostart_checkbox)
        system_options.addWidget(self.close_to_tray_checkbox)
        system_options.addWidget(self.auto_open_downloads_checkbox)
        system_options.addStretch()
        card_layout.addLayout(system_options)
        self.integration_status = QLabel(
            "Каталог можно закрепить в Проводнике Windows или файловом менеджере Linux."
        )
        self.integration_status.setProperty("muted", True)
        self.integration_status.setWordWrap(True)
        card_layout.addWidget(self.integration_status)
        layout.addWidget(card)

        drive_card = QFrame()
        self.drive_card = drive_card
        drive_card.setProperty("card", True)
        drive_layout = QVBoxLayout(drive_card)
        drive_title = QLabel("Диск в Проводнике Windows")
        drive_title.setStyleSheet("font-weight: 700; font-size: 17px;")
        drive_description = QLabel(
            "Файлы видны как обычный диск, скачиваются при открытии и отправляются на сервер "
            "после сохранения. Для каждого сервера используется отдельная буква."
        )
        drive_description.setProperty("muted", True)
        drive_description.setWordWrap(True)
        drive_controls = QHBoxLayout()
        self.drive_enabled_checkbox = QCheckBox("Подключать автоматически")
        self.drive_enabled_checkbox.toggled.connect(self._drive_settings_changed)
        self.drive_letter_selector = QComboBox()
        for letter in "STUVWXYZRQPONMLKJIHGFED":
            self.drive_letter_selector.addItem(f"Диск {letter}:", letter)
        self.drive_letter_selector.currentIndexChanged.connect(self._drive_settings_changed)
        self.drive_open_button = QPushButton("Открыть диск")
        self.drive_open_button.clicked.connect(self.open_windows_drive)
        drive_controls.addWidget(self.drive_enabled_checkbox)
        drive_controls.addWidget(self.drive_letter_selector)
        drive_controls.addWidget(self.drive_open_button)
        drive_controls.addStretch()
        self.drive_status = QLabel("Диск ещё не подключён")
        self.drive_status.setProperty("muted", True)
        self.drive_status.setWordWrap(True)
        drive_layout.addWidget(drive_title)
        drive_layout.addWidget(drive_description)
        drive_layout.addLayout(drive_controls)
        drive_layout.addWidget(self.drive_status)
        layout.addWidget(drive_card)
        self.offline_summary = QLabel("Индекс офлайн-файлов пуст")
        self.offline_summary.setProperty("muted", True)
        layout.addWidget(self.offline_summary)
        self.offline_table = QTableWidget(0, 4)
        self.offline_table.setHorizontalHeaderLabels(["Файл", "Состояние", "Размер", "Сервер"])
        self.offline_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.offline_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.offline_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.offline_table.verticalHeader().setVisible(False)
        self.offline_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        self.offline_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.ResizeToContents
        )
        self.offline_table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.ResizeToContents
        )
        self.offline_table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.ResizeToContents
        )
        self.offline_table.itemSelectionChanged.connect(self._update_offline_actions)
        self.offline_table.doubleClicked.connect(self.open_offline_selected)
        layout.addWidget(self.offline_table, 1)
        actions = QHBoxLayout()
        self.offline_open_button = QPushButton("Открыть")
        self.offline_open_button.clicked.connect(self.open_offline_selected)
        self.offline_upload_button = QPushButton("Отправить локальную версию")
        self.offline_upload_button.clicked.connect(self.upload_offline_selected)
        self.offline_download_button = QPushButton("Скачать серверную версию")
        self.offline_download_button.clicked.connect(self.download_offline_selected)
        self.offline_remove_button = QPushButton("Убрать из индекса")
        self.offline_remove_button.clicked.connect(self.remove_offline_selected)
        actions.addWidget(self.offline_open_button)
        actions.addWidget(self.offline_upload_button)
        actions.addWidget(self.offline_download_button)
        actions.addWidget(self.offline_remove_button)
        actions.addStretch()
        layout.addLayout(actions)
        self._update_offline_actions()
        return page

    def import_access_file(self) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self,
            "Импортировать файл доступа Cloud Storage",
            "",
            "Cloud Storage access (*.cloud-access.json *.json)",
        )
        if not selected:
            return
        path = Path(selected)
        try:
            if path.stat().st_size > 64 * 1024:
                raise ValueError("файл доступа слишком большой")
            value = json.loads(path.read_text(encoding="utf-8"))
            access_format = str(value.get("format", ""))
            if access_format not in {"cloud-storage-access-v1", "cloud-storage-access-v2"}:
                raise ValueError("неподдерживаемый формат файла доступа")
            addresses = value.get("addresses")
            if not isinstance(addresses, list) or not addresses:
                raise ValueError("в файле нет адреса сервера")
            address = str(addresses[0]).strip()
            code = str(value.get("one_time_code", "")).strip()
            username = str(value.get("username", "")).strip()
            fingerprints = value.get("certificate_fingerprints") or {}
            fingerprint = (
                str(fingerprints.get(address) if isinstance(fingerprints, dict) else "").strip()
                or str(value.get("certificate_fingerprint", "")).strip()
            )
            if not address or not code or not username:
                raise ValueError("в файле не хватает данных входа")
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            QMessageBox.warning(self, "Файл не импортирован", str(exc))
            return
        self.server_url.setText(address)
        login_link = str(value.get("login_link") or "").strip()
        if not login_link:
            login_link = build_pairing_uri(
                code,
                address,
                fingerprint,
                username,
                alternate_addresses=[str(item) for item in addresses[1:]],
            )
        self.pairing_code.setText(login_link)
        self.username.setText(username)
        self.fingerprint.setText(fingerprint)
        self._set_connection_mode(1)
        if access_format == "cloud-storage-access-v2":
            self.connection_detail.setText(
                "Файл проверен. Отправляем устройство администратору на подтверждение…"
            )
            QTimer.singleShot(0, self.connect_device)
        else:
            QMessageBox.information(
                self,
                "Данные входа загружены",
                "Это старый файл доступа. Введите пароль и нажмите «Подключиться по ссылке».",
            )

    def _load_profile(self) -> None:
        self._refresh_server_selector()
        self.selected_server_label.setText("Сервер: " + self.profile.server_name)
        self.server_url.setText(self.profile.server_url)
        self.fingerprint.setText(self.profile.certificate_fingerprint)
        self.device_name.setText(self.profile.device_name or platform.node() or "Мой компьютер")
        self.username.setText(self.profile.username)
        self.account_username.setText(self.profile.username)
        self.account_current_password.clear()
        self.cache_path.setText(self.profile.download_directory)
        self.cache_limit_selector.blockSignals(True)
        self.cache_limit_selector.setValue(self.profile.cache_limit_gib)
        self.cache_limit_selector.blockSignals(False)
        self.drive_enabled_checkbox.blockSignals(True)
        self.drive_enabled_checkbox.setChecked(self.profile.drive_enabled)
        self.drive_enabled_checkbox.blockSignals(False)
        self.drive_letter_selector.blockSignals(True)
        active_letter = self.profile.drive_letters.get(
            self.profile.last_space_id, self.profile.drive_letter
        )
        index = self.drive_letter_selector.findData(active_letter)
        self.drive_letter_selector.setCurrentIndex(max(0, index))
        self.drive_letter_selector.blockSignals(False)
        supported = platform.system() == "Windows"
        self.drive_enabled_checkbox.setEnabled(supported)
        self.drive_letter_selector.setEnabled(supported and self.profile.drive_enabled)
        self.drive_open_button.setEnabled(False)
        self.close_to_tray_checkbox.blockSignals(True)
        self.close_to_tray_checkbox.setChecked(self.profile.close_to_tray)
        self.close_to_tray_checkbox.blockSignals(False)
        self.auto_open_downloads_checkbox.blockSignals(True)
        self.auto_open_downloads_checkbox.setChecked(self.profile.open_downloads_automatically)
        self.auto_open_downloads_checkbox.blockSignals(False)
        self.autostart_checkbox.blockSignals(True)
        try:
            self.autostart_checkbox.setChecked(autostart_enabled())
        except OSError:
            self.autostart_checkbox.setChecked(False)
        self.autostart_checkbox.blockSignals(False)
        self._set_connection_state(self.profile.device_status)
        self.status_button.setEnabled(bool(self.token))
        self.forget_button.setEnabled(bool(self.token))
        self.remote_login_button.setEnabled(bool(self.token))

    def _refresh_server_selector(self) -> None:
        profiles = self.store.list_profiles()
        self.server_selector.blockSignals(True)
        self.server_selector.clear()
        selected = 0
        for index, profile in enumerate(profiles):
            name = profile.server_name.strip() or "Сервер"
            indicator = "●" if profile.device_status == "trusted" else "○"
            self.server_selector.addItem(f"{indicator} {name}", profile.profile_id)
            if profile.profile_id == self.profile.profile_id:
                selected = index
        self.server_selector.setCurrentIndex(selected)
        self.server_selector.blockSignals(False)
        connected = sum(item.device_status == "trusted" for item in profiles)
        self.connections_summary.setText(f"Подключено серверов: {connected} из {len(profiles)}")
        self.connections_summary.setToolTip(
            "Зелёная точка означает доступное активное соединение. Клиент проверяет все сохранённые серверы."
        )

    def _server_name(self, server_url: str) -> str:
        normalized = server_url.rstrip("/")
        for profile in self.store.list_profiles():
            if profile.server_url.rstrip("/") == normalized:
                return profile.server_name.strip() or "Сохранённый сервер"
        return "Сохранённый сервер"

    def _activate_profile(self, profile: ClientProfile) -> None:
        self._profile_generation += 1
        self._connection_check_running = False
        self.profile = profile
        self.vault = DeviceTokenVault(self.store.data_directory, profile.profile_id)
        self.session_vault = RemoteSessionVault(self.store.data_directory, profile.profile_id)
        self.account_vault = AccountCredentialVault(self.store.data_directory, profile.profile_id)
        self.token = self.vault.load()
        self.remote_session = self.session_vault.load()
        self.api = None
        self.current_directory = ""
        self.password.clear()
        self.pairing_code.clear()
        self.server_code.clear()
        self.connect_button.setEnabled(True)
        self.account_login_button.setEnabled(True)
        self.signup_button.setEnabled(True)
        self._set_spaces([])
        self._load_profile()
        self.selected_server_label.setText("Сервер: " + self.profile.server_name)
        self.signup_code.clear()
        self.signup_repeat.clear()
        if self.token:
            QTimer.singleShot(0, self.refresh_connection)

    def switch_server(self, index: int) -> None:
        if index < 0:
            return
        profile_id = str(self.server_selector.itemData(index) or "")
        if not profile_id or profile_id == self.profile.profile_id:
            return
        try:
            profile = self.store.set_active(profile_id)
        except KeyError:
            self._refresh_server_selector()
            return
        self._activate_profile(profile)

    def add_server(self) -> None:
        profile = self.store.add_profile()
        self._activate_profile(profile)
        self.server_code.setFocus()

    def remove_server(self) -> None:
        response = QMessageBox.question(
            self,
            "Удалить сохранённый сервер?",
            "Будет удалён только локальный профиль и его токен. Файлы на сервере и локальные "
            "офлайн-копии останутся на месте.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        removed_url = self.profile.server_url.rstrip("/")
        for transfer in self.transfer_store.list():
            if transfer.server_url.rstrip("/") == removed_url and transfer.status in {
                "queued",
                "running",
            }:
                self.transfer_store.set_status(
                    transfer.id,
                    "paused",
                    "Профиль сервера удалён — передача приостановлена",
                )
        removed_profile_id = self.profile.profile_id
        self.drive_manager.stop(removed_profile_id)
        self.vault.clear()
        self.session_vault.clear()
        self.account_vault.clear()
        profile = self.store.remove_profile(self.profile.profile_id)
        self._activate_profile(profile)
        self._refresh_transfer_cards()

    def connect_device(self) -> None:
        raw_code = self.pairing_code.text().strip()
        try:
            invitation = parse_pairing_uri(raw_code)
        except ValueError as exc:
            QMessageBox.warning(self, "Неверное приглашение", str(exc))
            return
        if invitation is not None:
            if invitation.server_url:
                self.server_url.setText(invitation.server_url)
            self.fingerprint.setText(invitation.certificate_fingerprint)
            if invitation.username:
                self.username.setText(invitation.username)
            raw_code = invitation.code
            alternate_addresses = invitation.alternate_addresses
        else:
            alternate_addresses = ()
        try:
            server_url = validate_server_url(self.server_url.text())
        except ValueError as exc:
            QMessageBox.warning(self, "Неверные параметры подключения", str(exc))
            return
        code = raw_code
        device_name = self.device_name.text().strip()
        if not code or not device_name:
            QMessageBox.warning(
                self,
                "Проверьте данные",
                "Введите код подключения из Server Manager и название устройства.",
            )
            return
        self.connect_button.setEnabled(False)
        self.connection_detail.setText("Проверяем сервер и отправляем запрос на подключение…")
        profile_id = self.profile.profile_id
        invitation_fingerprint = self.fingerprint.text().strip()

        def pair() -> dict[str, Any]:
            candidates = [server_url, *alternate_addresses]
            for candidate in dict.fromkeys(candidates):
                candidate_fingerprint = (
                    invitation_fingerprint
                    if self._needs_pinned_server_certificate(candidate)
                    else ""
                )
                candidate_api = ClientApi(
                    candidate,
                    certificate_fingerprint=candidate_fingerprint,
                )
                try:
                    try:
                        health = candidate_api.health()
                    except (ClientApiError, ClientConnectionError, ValueError):
                        continue
                    # The server can create a device before its response is lost.
                    # Never replay this request on an alternate address automatically.
                    try:
                        result = candidate_api.redeem_invitation(
                            code, None, device_name, platform.system()
                        )
                    except ClientConnectionError as exc:
                        raise ClientConnectionError(
                            "Связь оборвалась во время регистрации. Проверьте список устройств "
                            "в Manager перед повторной попыткой."
                        ) from exc
                finally:
                    candidate_api.close()
                return {
                    "health": health,
                    "pairing": result,
                    "profile_id": profile_id,
                    "server_url": candidate,
                    "fingerprint": candidate_fingerprint,
                    "trusted_endpoints": {
                        address: invitation_fingerprint
                        if self._needs_pinned_server_certificate(address)
                        else ""
                        for address in dict.fromkeys(candidates)
                    },
                }
            raise ClientConnectionError(
                "Подключение не принято ни по одному адресу из кода. "
                "Для интернета сначала дождитесь рабочего публичного адреса в Server Manager; "
                "для локальной сети проверьте, что оба компьютера находятся в одной сети."
            )

        self._start_task(
            pair,
            self._pairing_complete,
            lambda message: self._connection_failed_for(profile_id, message),
        )

    def refresh_public_catalog(self):
        self.home_page.catalog_status.setText("Проверяем доступные серверы…")
        self._start_task(
            fetch_public_servers,
            self.home_page.set_servers,
            lambda message: self.home_page.catalog_status.setText(
                "Каталог недоступен: " + message + ". Сохранённые аккаунты доступны слева."
            ),
        )

    def open_saved_profile(self, profile_id):
        self._activate_profile(self.store.set_active(profile_id))
        self._show_page(self.files_page if self.token else self.connection_page)

    def open_signup_website(self):
        from cloud_storage.client.identity import IDENTITY_ORIGIN

        QDesktopServices.openUrl(QUrl(IDENTITY_ORIGIN + "/account/"))

    def login_identity(self, migrate=False):
        if getattr(self, "_identity_busy", False):
            return
        self._show_page(self.home_page)
        self._set_identity_busy(True)
        from cloud_storage.client.identity import IdentityClient

        authority = IdentityClient(self.store.data_directory)
        self.home_page.status.setText("Подтвердите вход в браузере…")

        def finish(rows):
            self._set_identity_busy(False)
            if not rows:
                self.home_page.status.setText(
                    "У аккаунта пока нет серверов. Примите приглашение на сайте или привяжите свой сервер."
                )
                return
            labels = [
                row["name"] + (" · в сети" if row["online"] else " · нет ответа") for row in rows
            ]
            selected, ok = (
                (labels[0], True)
                if len(rows) == 1
                else QInputDialog.getItem(self, "Мои серверы", "Выберите сервер", labels, 0, False)
            )
            if not ok:
                return
            row = rows[labels.index(selected)]
            if not row.get("online"):
                self._identity_login_failed(
                    "Сервер сейчас выключен или не отвечает. Повторите позже."
                )
                return
            legacy = None
            known_identity = next(
                (
                    p
                    for p in self.store.list_profiles()
                    if p.server_id == row["id"]
                    and (
                        DeviceTokenVault(self.store.data_directory, p.profile_id).load() or ""
                    ).startswith("csi_")
                ),
                None,
            )
            old_profile = next(
                (
                    p
                    for p in self.store.list_profiles()
                    if p.username
                    and p.server_url.rstrip("/") == row["url"].rstrip("/")
                    and not (
                        DeviceTokenVault(self.store.data_directory, p.profile_id).load() or ""
                    ).startswith("csi_")
                ),
                None,
            )
            if (
                known_identity is None
                and (migrate or old_profile is not None)
                and QMessageBox.question(
                    self,
                    "Существующие файлы",
                    "На этом сервере уже есть ваш старый аккаунт? Свяжите его сейчас, чтобы сохранить доступ к прежним файлам.\n\nНажмите «Нет», только если хотите новое отдельное пространство.",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                == QMessageBox.StandardButton.Yes
            ):
                username, ok = QInputDialog.getText(
                    self, "Старый аккаунт сервера", "Логин старого аккаунта:"
                )
                if not ok:
                    return
                password, ok = QInputDialog.getText(
                    self,
                    "Подтверждение старого аккаунта",
                    "Старый пароль этого сервера:",
                    QLineEdit.EchoMode.Password,
                )
                if not ok:
                    return
                legacy = {"username": username, "password": password}

            def connect():
                grant = authority.ticket(row["id"])
                ticket = "csi_" + grant["ticket"]
                candidate = ClientApi(row["url"], token=ticket)
                try:
                    if legacy:
                        candidate._json_request(
                            "/v1/identity/link-legacy",
                            method="POST",
                            payload={"ticket": ticket, **legacy},
                        )
                        grant = authority.ticket(row["id"])
                        ticket = "csi_" + grant["ticket"]
                        candidate.token = ticket
                    device = candidate._json_request("/v1/auth/identity-session")["device"]
                    health = {**candidate.health(), "server_name": row["name"]}
                finally:
                    candidate.close()
                return {
                    "pairing": {"device": device, "device_token": ticket},
                    "health": health,
                    "server_url": row["url"],
                    "profile_id": self.profile.profile_id,
                }

            profile = next(
                (
                    p
                    for p in self.store.list_profiles()
                    if p.server_id == row["id"]
                    or (legacy and p.server_url.rstrip("/") == row["url"].rstrip("/"))
                ),
                None,
            )
            if profile is None:
                profile = self.store.add_profile()
                profile.server_id = row["id"]
                profile.server_url = row["url"]
                profile.server_name = row["name"]
                self.store.save(profile)
            self._activate_profile(self.store.set_active(profile.profile_id))
            self._show_page(self.home_page)
            self._set_identity_busy(True)

            def connected(result):
                self._set_identity_busy(False)
                self._pairing_complete(result)

            self._start_task(connect, connected, self._identity_login_failed)

        def login():
            if authority.vault.load():
                try:
                    return authority.request("/v2/servers")["servers"]
                except (ValueError, OSError):
                    pass
            return authority.login()

        self._start_task(login, finish, self._identity_login_failed)

    def _set_identity_busy(self, busy):
        self._identity_busy = busy
        self.home_page.identity_button.setEnabled(not busy)
        self.home_page.identity_button.setText("Подтвердите вход в браузере…" if busy else "Войти")
        self.server_select_button.setEnabled(not busy)

    def _identity_login_failed(self, message):
        self._set_identity_busy(False)
        self.home_page.status.setText(message)
        self.statusBar().showMessage(message, 15000)

    def open_drive_setup(self):
        self._show_page(self.drive_page)
        self.account_status.setText(
            "Войдите, затем включите «Диск в Проводнике» и выберите букву ниже. Подключение использует ваш аккаунт."
        )

    def open_advanced_settings(self):
        menu = QMenu(self)
        for label, target in [
            ("Прежний вход", self.connection_page),
            ("Сохранённые подключения", self.home_page),
            ("Обновления", self.update_page),
            ("Помощь", self.help_page),
        ]:
            menu.addAction(label, lambda checked=False, page=target: self._show_page(page))
        menu.exec(self.mapToGlobal(self.rect().center()))

    def show_owner_guide(self):
        QMessageBox.information(
            self,
            "Запустить свой сервер",
            "1. Установите и откройте Cloud Storage Server Manager на Windows.\n"
            "2. На главной нажмите «Настроить сервер по шагам»: создайте аккаунт, проверьте диски и интернет-доступ.\n"
            "3. Нажмите «Пригласить человека» и скопируйте приглашение.\n"
            "4. В клиенте нажмите «Выбрать сервер / открыть приглашение», вставьте код и войдите в свой аккаунт.\n"
            "Если новое устройство ожидает разрешения: Server Manager → Главная → Подтвердить новые устройства.",
        )

    def choose_network_server(self):
        dialog = DirectoryDialog(self.store.data_directory, self)
        if not dialog.exec() or not dialog.selected:
            return
        self.select_catalog_server(dialog.selected)

    def select_catalog_server(self, server):
        profile = next(
            (
                item
                for item in self.store.list_profiles()
                if (item.network_id == server["network_id"] and item.server_id == server["id"])
                or (not item.server_id and item.server_url == server["url"])
            ),
            None,
        )
        if profile is None:
            profile = self.store.add_profile()
        profile.extra_fields["public_registration"] = server.get("registration") == "open"
        profile.network_id = server["network_id"]
        profile.server_id = server["id"]
        profile.server_url = server["url"]
        profile.server_name = server["name"]
        profile.certificate_fingerprint = ""
        profile.trusted_endpoints = {server["url"]: ""}
        self.store.save(profile)
        self._activate_profile(profile)
        self.selected_server_label.setText("Сервер: " + server["name"])
        self._show_page(self.files_page if self.token else self.connection_page)
        self.home_page.set_profiles(self.store.list_profiles())
        self.signup_toggle.setText(
            "Создать аккаунт · 100 ГБ"
            if server.get("registration") == "open"
            else "Создать аккаунт по приглашению"
        )
        self.signup_button.setText(
            "Создать аккаунт"
            if server.get("registration") == "open"
            else "Создать аккаунт по приглашению"
        )
        self.signup_code.setText(server.get("signup", ""))
        if server.get("signup") and not self.token:
            self.toggle_registration(True)

    def toggle_registration(self, enabled=None):
        if enabled is None or enabled is False:
            enabled = self.signup_code.isHidden()
        for widget in (self.signup_code, self.signup_repeat, self.signup_button):
            widget.setVisible(bool(enabled))
        self.signup_code.setVisible(
            bool(enabled) and not self.profile.extra_fields.get("public_registration")
        )
        self.signup_toggle.setText(
            "Скрыть создание аккаунта" if enabled else "Нет аккаунта? Создать по приглашению"
        )

    def register_new_account(self):
        if not self.signup_button.isEnabled() or not self.account_login_button.isEnabled():
            return
        username = self.username.text().strip().casefold()
        password = self.password.text()
        code = self.signup_code.text().strip()
        if len(username) < 3 or len(password) < 8 or password != self.signup_repeat.text():
            QMessageBox.warning(
                self,
                "Проверьте данные",
                "Нужны логин от 3 символов и совпадающие пароли от 8 символов.",
            )
            return
        if not code and self.profile.extra_fields.get("public_registration"):
            profile_id, url = self.profile.profile_id, self.profile.server_url
            self.signup_button.setEnabled(False)

            def signup():
                candidate = ClientApi(url)
                try:
                    return candidate.signup(username, password)
                finally:
                    candidate.close()

            def created(result):
                self.signup_button.setEnabled(True)
                if profile_id != self.profile.profile_id:
                    return
                self.password.clear()
                self.signup_repeat.clear()
                for widget in (self.signup_code, self.signup_repeat, self.signup_button):
                    widget.hide()
                self.connection_detail.setText(
                    "Аккаунт создан. Введите выбранный пароль и нажмите «Войти». Лимит: 100 ГБ."
                )
                self.home_page.set_profiles(self.store.list_profiles())

            def failed(message):
                self.signup_button.setEnabled(True)
                self._connection_failed_for(profile_id, message)

            self._start_task(signup, created, failed)
            return
        try:
            if code.startswith("CSJ1."):
                group, _, server, code = parse_invitation(code)
                if group != self.profile.network_id or server != self.profile.server_id:
                    raise ValueError(
                        "Приглашение выдано для другого сервера. Откройте его через «Выбрать сервер»."
                    )
            import re

            if not re.fullmatch(r"CSA1\.[A-Za-z0-9_-]{43}", code):
                raise ValueError("Нужно приглашение владельца для создания аккаунта.")
        except ValueError as error:
            QMessageBox.warning(self, "Проверьте приглашение", str(error))
            return
        profile_id = self.profile.profile_id
        url = self.profile.server_url
        device_name = self.device_name.text().strip() or "Мой компьютер"
        self.signup_button.setEnabled(False)

        def register():
            candidate = ClientApi(url)
            try:
                return {
                    "health": candidate.health(),
                    "pairing": candidate.register_account(
                        username, password, code, device_name, platform.system()
                    ),
                    "profile_id": profile_id,
                    "server_url": url,
                    "fingerprint": "",
                }
            finally:
                candidate.close()

        def done(result):
            self.signup_button.setEnabled(True)
            self.signup_code.clear()
            self.signup_repeat.clear()
            self._pairing_complete(result)

        def failed(message):
            self.signup_button.setEnabled(True)
            self._connection_failed_for(profile_id, message)

        self._start_task(register, done, failed)

    def login_new_device(self) -> None:
        if not self.account_login_button.isEnabled() or not self.signup_button.isEnabled():
            return
        username = self.username.text().strip().casefold()
        password = self.password.text()
        device_name = self.device_name.text().strip()
        if len(username) < 3 or not password or not device_name:
            QMessageBox.warning(
                self,
                "Проверьте данные",
                "Нужны логин, пароль и название устройства.",
            )
            return
        server_url = self.profile.server_url
        self.server_url.setText(server_url)
        self.fingerprint.clear()
        self.account_login_button.setEnabled(False)
        self.signup_button.setEnabled(False)
        self.connection_detail.setText(
            "Проверяем логин и отправляем запрос на подтверждение устройства…"
        )
        profile_id = self.profile.profile_id

        def login() -> dict[str, Any]:
            candidates: list[tuple[str, str]] = [(server_url, self.fingerprint.text().strip())]
            for candidate, candidate_fingerprint in dict.fromkeys(candidates):
                candidate_api = ClientApi(
                    candidate,
                    certificate_fingerprint=candidate_fingerprint,
                )
                try:
                    health = candidate_api.health()
                except (ClientApiError, ClientConnectionError, ValueError):
                    continue
                result = candidate_api.login_new_device(
                    username, password, device_name, platform.system()
                )
                if not result.get("remote_session_token"):
                    legacy_api = ClientApi(
                        candidate,
                        token=result["device_token"],
                        certificate_fingerprint=candidate_fingerprint,
                    )
                    try:
                        session = legacy_api.create_remote_session(username, password)
                        result["remote_session_token"] = session["session_token"]
                    except (ClientApiError, ClientConnectionError):
                        pass  # Keep the device even if session creation needs a retry.
                    finally:
                        legacy_api.close()
                return {
                    "health": health,
                    "pairing": result,
                    "profile_id": profile_id,
                    "server_url": candidate,
                    "fingerprint": candidate_fingerprint,
                }
            raise ClientConnectionError(
                "Наш сервер сейчас недоступен. Проверьте подключение к интернету и повторите вход."
            )

        self._start_task(
            login,
            self._pairing_complete,
            lambda message: self._connection_failed_for(profile_id, message),
        )

    def _pairing_complete(self, result: object) -> None:
        payload = result if isinstance(result, dict) else {}
        if payload.get("profile_id") != self.profile.profile_id:
            return
        pairing = payload.get("pairing", {})
        remembered_session = str(pairing.get("remote_session_token") or "")
        device = pairing.get("device", {})
        token = pairing.get("device_token", "")
        try:
            self.vault.store(token)
            if remembered_session:
                self.session_vault.store(remembered_session)
            else:
                self.session_vault.clear()
            self.remote_session = remembered_session or None
        except (OSError, ValueError) as exc:
            self.connect_button.setEnabled(True)
            self.account_login_button.setEnabled(True)
            self.signup_button.setEnabled(True)
            QMessageBox.critical(self, "Токен не сохранён", str(exc))
            return
        self.token = token
        selected_url = str(payload.get("server_url") or self.server_url.text()).rstrip("/")
        selected_fingerprint = str(payload.get("fingerprint", self.fingerprint.text())).strip()
        self.server_url.setText(selected_url)
        self.fingerprint.setText(selected_fingerprint)
        self.profile.server_url = selected_url
        self.profile.certificate_fingerprint = selected_fingerprint
        self.profile.trusted_endpoints = dict(
            payload.get("trusted_endpoints") or {selected_url: selected_fingerprint}
        )
        health = payload.get("health", {})
        self.profile.server_name = str(health.get("server_name") or "Домашнее облако")
        self.profile.device_id = str(device.get("id", ""))
        self.profile.device_name = self.device_name.text().strip()
        self.profile.device_status = str(device.get("status", "pending"))
        self.profile.username = str(device.get("username", ""))
        self.account_username.setText(self.profile.username)
        self.store.save(self.profile)
        self._refresh_server_selector()
        self.password.clear()
        self.pairing_code.clear()
        self.connect_button.setEnabled(True)
        self.account_login_button.setEnabled(True)
        self.signup_button.setEnabled(True)
        self.status_button.setEnabled(True)
        self.forget_button.setEnabled(True)
        self.remote_login_button.setEnabled(True)
        pairing_state = str(device.get("status", "trusted"))
        self._set_connection_state(pairing_state)
        initial_username = str(pairing.get("initial_username") or "")
        initial_password = str(pairing.get("initial_password") or "")
        if initial_username and initial_password:
            self.account_vault.store(initial_username, initial_password)
            QApplication.clipboard().setText(
                f"Логин: {initial_username}\nПароль: {initial_password}"
            )
            self.account_username.setText(initial_username)
            self.account_current_password.setText(initial_password)
            QMessageBox.information(
                self,
                "Аккаунт создан",
                f"Логин: {initial_username}\nПароль: {initial_password}\n\n"
                "Данные уже скопированы в буфер обмена. Их можно изменить во вкладке «Аккаунт».",
            )
        elif pairing_state == "trusted":
            self.connection_detail.setText("Вы вошли. Загружаем личное пространство…")
            self.home_page.set_profiles(self.store.list_profiles())
            self.refresh_connection()
            self._show_page(self.files_page)
        else:
            self.connection_detail.setText(
                "Вход ожидает подтверждения владельца закрытого сервера. Server Manager → Главная → Подтвердить новые устройства."
            )

    def _account_api(self) -> ClientApi:
        if not self.token or self.profile.device_status != "trusted":
            raise ClientConnectionError("Сначала подключите клиент к серверу")
        return ClientApi(
            self.profile.server_url,
            token=self.token,
            certificate_fingerprint=self.profile.certificate_fingerprint,
            remote_session=self.remote_session,
        )

    def refresh_account(self) -> None:
        unified = bool(self.token and self.token.startswith("csi_"))
        self.identity_account_button.setVisible(unified)
        self.account_new_password_button.setVisible(not unified)
        self.account_save_button.setVisible(not unified)
        self.account_help_text.setText(
            "Email, пароль, защита входа и устройства управляются в личном кабинете Cloud Storage."
            if unified
            else "Логин и пароль сохраняются в защищённом хранилище Windows."
        )
        self.account_username.setEnabled(not unified)
        self.account_current_password.setEnabled(not unified)
        self.account_save_button.setEnabled(not unified)
        if unified:
            self.account_current_password.clear()
            self.account_new_password.clear()
            self.account_repeat_password.clear()
            self.account_new_password.setEnabled(False)
            self.account_repeat_password.setEnabled(False)
        self.account_refresh_button.setEnabled(False)
        self.account_status.setText("Получаем данные аккаунта…")

        def loaded(result: object) -> None:
            self.account_refresh_button.setEnabled(True)
            account = result if isinstance(result, dict) else {}
            username = str(account.get("username") or "")
            self.account_username.setText(username)
            self.account_current_password.clear()
            self.profile.username = username
            self.store.save(self.profile)
            role = "Администратор" if account.get("role") == "admin" else "Пользователь"
            quota = account.get("quota_bytes")
            quota_text = f" · Лимит: {quota / 1024**3:g} ГБ" if quota else ""
            access = "\n".join(
                f"{item.server_name} · @{item.username}"
                for item in self.store.list_profiles()
                if item.username
                and DeviceTokenVault(self.store.data_directory, item.profile_id).load()
            )
            self.account_status.setText(
                f"Аккаунт активен · Роль: {role}{quota_text}\nВаши сохранённые серверы:\n{access}"
                + (
                    "\nЕдиный аккаунт: пароль, email и устройства управляются на сайте Cloud Storage."
                    if unified
                    else ""
                )
            )
            self.home_page.account.setText(f"@{username}{quota_text}")

        def failed(message: str) -> None:
            self.account_refresh_button.setEnabled(True)
            self.account_status.setText(message)

        self._start_task(lambda: self._account_api().account(), loaded, failed)

    def save_account_credentials(self) -> None:
        if self.token and self.token.startswith("csi_"):
            from cloud_storage.client.identity import IDENTITY_ORIGIN

            QDesktopServices.openUrl(QUrl(IDENTITY_ORIGIN + "/account/#view=account"))
            return
        username = self.account_username.text().strip().casefold()
        new_password = self.account_new_password.text()
        repeated = self.account_repeat_password.text()
        current_password = self.account_current_password.text()
        if not current_password:
            QMessageBox.warning(
                self,
                "Введите текущий пароль",
                "Для изменения логина или пароля подтвердите текущий пароль.",
            )
            return
        if len(username) < 3:
            QMessageBox.warning(self, "Проверьте данные", "Введите логин длиной от 3 символов.")
            return
        if self.account_new_password.isEnabled() and not new_password:
            QMessageBox.warning(self, "Проверьте данные", "Новый пароль не может быть пустым.")
            return
        if new_password != repeated:
            QMessageBox.warning(self, "Пароли не совпадают", "Повторите новый пароль без ошибок.")
            return
        self.account_save_button.setEnabled(False)
        self.account_status.setText("Сохраняем новые данные…")

        def changed(result: object) -> None:
            self.account_save_button.setEnabled(True)
            account = result if isinstance(result, dict) else {}
            if account.get("new_remote_session"):
                self.session_vault.store(account["new_remote_session"])
                self.remote_session = account["new_remote_session"]
                self.api = None
            self.profile.username = str(account.get("username") or username)
            self.username.setText(self.profile.username)
            self.store.save(self.profile)
            self.account_vault.clear()
            self.account_current_password.clear()
            self.account_new_password.clear()
            self.account_repeat_password.clear()
            self.account_new_password.setEnabled(False)
            self.account_repeat_password.setEnabled(False)
            self.account_status.setText("Данные изменены. Пароль открытым не хранится.")
            self.refresh_connection()
            QMessageBox.information(
                self,
                "Аккаунт обновлён",
                "Новые данные действуют для входа через браузер и на других устройствах.",
            )

        def failed(message: str) -> None:
            self.account_save_button.setEnabled(True)
            friendly = {
                "username already exists": "Этот логин уже используется.",
                "invalid username or password": "Текущий пароль введён неверно.",
            }.get(message, message)
            self.account_status.setText(friendly)
            QMessageBox.warning(self, "Данные не изменены", friendly)

        def update_credentials():
            candidate = self._account_api()
            try:
                account = candidate.change_account_credentials(
                    username=username,
                    new_password=new_password or None,
                    current_password=current_password,
                )
                if new_password:
                    account["new_remote_session"] = candidate.create_remote_session(
                        username, new_password
                    )["session_token"]
                return account
            finally:
                candidate.close()

        self._start_task(update_credentials, changed, failed)

    def open_identity_account(self) -> None:
        from cloud_storage.client.identity import IDENTITY_ORIGIN

        QDesktopServices.openUrl(QUrl(IDENTITY_ORIGIN + "/account/#view=account"))

    def _begin_new_password(self) -> None:
        if self.token and self.token.startswith("csi_"):
            self.save_account_credentials()
            return
        self.account_new_password.setEnabled(True)
        self.account_repeat_password.setEnabled(True)
        self.account_new_password.clear()
        self.account_repeat_password.clear()
        self.account_new_password.setFocus()

    def _copy_account_credentials(self) -> None:
        username = self.account_username.text().strip()
        password = self.account_current_password.text()
        if not username or not password:
            QMessageBox.information(self, "Данные ещё не сохранены", "Сначала задайте пароль.")
            return
        QApplication.clipboard().setText(f"Логин: {username}\nПароль: {password}")
        self.account_status.setText("Логин и пароль скопированы")

    def discover_lan_servers(self) -> None:
        self.discover_button.setEnabled(False)
        self.connection_detail.setText("Ищем Cloud Storage Server в локальной сети…")
        self._start_task(
            discover_servers,
            self._discovery_complete,
            self._discovery_failed,
        )

    def _discovery_complete(self, result: object) -> None:
        self.discover_button.setEnabled(True)
        servers = result if isinstance(result, list) else []
        servers = [item for item in servers if isinstance(item, DiscoveredServer)]
        if not servers:
            self.connection_detail.setText(
                "Сервер не найден. Проверьте, что LAN-доступ включён и разрешён в частной сети Windows."
            )
            return
        selected = servers[0]
        if len(servers) > 1:
            labels = [f"{item.server_name} — {item.url}" for item in servers]
            label, accepted = QInputDialog.getItem(
                self,
                "Найденные серверы",
                "Выберите сервер:",
                labels,
                0,
                False,
            )
            if not accepted:
                return
            selected = servers[labels.index(label)]
        self.server_url.setText(selected.url)
        self.fingerprint.setText(selected.fingerprint)
        self.profile.server_name = selected.server_name
        self.connection_title.setText(f"Найден сервер «{selected.server_name}»")
        short = selected.display_fingerprint[:23]
        self.connection_detail.setText(
            f"Адрес и TLS-отпечаток заполнены. Перед вводом пароля сверьте начало отпечатка "
            f"с Server Manager: {short}…"
        )

    def _discovery_failed(self, message: str) -> None:
        self.discover_button.setEnabled(True)
        self.connection_detail.setText(f"Поиск сервера не выполнен: {message}")

    def refresh_connection(self) -> None:
        self._check_profile_connection(self.profile, force=True)

    def refresh_all_connections(self) -> None:
        for profile in self.store.list_profiles():
            self._check_profile_connection(profile)

    def _check_profile_connection(self, profile: ClientProfile, *, force: bool = False) -> None:
        profile_id = profile.profile_id
        if profile_id in self._profile_checks_running:
            return
        if not force and time.monotonic() < self._profile_retry_after.get(profile_id, 0.0):
            return
        try:
            token = DeviceTokenVault(self.store.data_directory, profile_id).load()
        except OSError:
            return
        if not token:
            return
        session = RemoteSessionVault(self.store.data_directory, profile_id).load()
        self._profile_checks_running.add(profile_id)
        if profile_id == self.profile.profile_id:
            self._connection_check_running = True
            if force or self.profile.device_status == "offline":
                self._set_connection_state("reconnecting")

        def is_current_check() -> bool:
            try:
                saved_token = DeviceTokenVault(self.store.data_directory, profile_id).load()
            except OSError:
                saved_token = None
            if saved_token == token:
                return True
            self._profile_checks_running.discard(profile_id)
            if profile_id == self.profile.profile_id:
                self._connection_check_running = False
            return False

        def on_success(result: object) -> None:
            if is_current_check():
                self._profile_connection_refreshed(result)

        def on_failure(message: str) -> None:
            if is_current_check():
                self._profile_connection_failed(profile_id, message)

        def check() -> dict[str, Any]:
            candidates: list[tuple[str, str, bool]] = [
                (profile.server_url, profile.certificate_fingerprint, False)
            ]
            candidates.extend(
                (url, fingerprint, True)
                for url, fingerprint in profile.trusted_endpoints.items()
                if url.rstrip("/") != profile.server_url.rstrip("/")
            )
            errors: list[str] = []
            discovery_attempted = False
            while candidates:
                server_url, fingerprint, recovered_address = candidates.pop(0)
                api = None
                try:
                    if recovered_address:
                        # Only origins explicitly saved during pairing (or a
                        # discovery result with the pinned certificate) are used.
                        probe = ClientApi(server_url, certificate_fingerprint=fingerprint)
                        try:
                            probe.health()  # No device credential in this probe.
                        finally:
                            probe.close()
                    api = ClientApi(
                        server_url,
                        token=token,
                        certificate_fingerprint=fingerprint,
                        remote_session=session,
                    )
                    api.health()
                    try:
                        status = api.pairing_status()
                    except ClientApiError as exc:
                        if exc.status_code in {401, 403} and exc.detail in {
                            "device token is invalid",
                            "invalid device token",
                        }:
                            return {
                                "status": {"status": "reconnect_required"},
                                "spaces": [],
                                "profile_id": profile_id,
                                "server_url": server_url,
                                "fingerprint": fingerprint,
                                "recovered_address": recovered_address,
                                "authorization_error": exc.detail,
                            }
                        raise
                    spaces = api.list_spaces() if status.get("status") == "trusted" else []
                    return {
                        "status": status,
                        "spaces": spaces,
                        "profile_id": profile_id,
                        "api": api,
                        "server_url": server_url,
                        "fingerprint": fingerprint,
                        "recovered_address": recovered_address,
                    }
                except (ClientApiError, ClientConnectionError, OSError, ValueError) as exc:
                    errors.append(str(exc))
                finally:
                    if api is not None:
                        api.close()
                if not discovery_attempted:
                    discovery_attempted = True
                    identity_pin = profile.certificate_fingerprint or next(
                        (pin for pin in profile.trusted_endpoints.values() if pin), ""
                    )
                    expected_fingerprint = identity_pin.replace(":", "").casefold()
                    if not expected_fingerprint:
                        continue
                    try:
                        discovered = discover_servers(timeout=2.0)
                    except OSError as exc:
                        errors.append(str(exc))
                        discovered = []
                    for server in discovered:
                        if server.fingerprint != expected_fingerprint:
                            continue
                        if server.url.rstrip("/") == profile.server_url.rstrip("/"):
                            continue
                        candidates.append((server.url, server.fingerprint, True))
            raise ClientConnectionError(
                errors[-1]
                if errors
                else "Сервер не найден в локальной сети и сохранённый адрес недоступен."
            )

        self._start_task(
            check,
            on_success,
            on_failure,
        )

    def login_google_device(self) -> None:
        device_name = self.device_name.text().strip() or platform.node() or "Мой компьютер"
        try:
            server_url = validate_server_url(self.server_url.text())
            api = ClientApi(
                server_url,
                certificate_fingerprint=self.fingerprint.text().strip(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Сервер не выбран", str(exc))
            return
        profile_id = self.profile.profile_id
        self.google_login_button.setEnabled(False)
        self.connection_detail.setText("Открываем защищённый вход Google в браузере…")

        def google_login() -> dict[str, Any]:
            health = api.health()
            client_id = str(health.get("google_oauth_client_id") or "")
            identity = authorize_google_identity(client_id)
            result = api.login_google_device(identity, device_name, platform.system())
            return {
                "health": health,
                "pairing": result,
                "profile_id": profile_id,
                "server_url": server_url,
                "fingerprint": self.fingerprint.text().strip(),
            }

        self._start_task(
            google_login,
            self._pairing_complete,
            lambda message: self._google_login_failed(profile_id, message),
        )

    @staticmethod
    def _needs_pinned_server_certificate(url: str) -> bool:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            return False
        host = parsed.hostname.casefold()
        if host in {"localhost"} or host.endswith(".local"):
            return True
        try:
            return ipaddress.ip_address(host).is_private
        except ValueError:
            return False

    def _google_login_failed(self, profile_id: str, message: str) -> None:
        self.google_login_button.setEnabled(True)
        self._connection_failed_for(profile_id, message)

    def login_remote(self) -> None:
        if not self.token:
            QMessageBox.warning(
                self,
                "Сначала подключите устройство",
                "Сначала войдите по логину или одноразовому коду и дождитесь подтверждения администратора.",
            )
            return
        username = self.username.text().strip().casefold()
        password = self.password.text()
        if len(username) < 3 or not password:
            QMessageBox.warning(
                self,
                "Проверьте данные",
                "Введите логин из Server Manager и пароль.",
            )
            return
        try:
            api = ClientApi(
                validate_server_url(self.server_url.text()),
                token=self.token,
                certificate_fingerprint=self.fingerprint.text(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Неверные параметры подключения", str(exc))
            return
        self.remote_login_button.setEnabled(False)
        profile_id = self.profile.profile_id

        def login() -> dict[str, Any]:
            result = api.create_remote_session(username, password)
            return {"session": result, "profile_id": profile_id}

        self._start_task(
            login,
            self._remote_login_complete,
            lambda message: self._remote_login_failed(profile_id, message),
        )

    def _remote_login_complete(self, result: object) -> None:
        payload = result if isinstance(result, dict) else {}
        if payload.get("profile_id") != self.profile.profile_id:
            return
        session = payload.get("session", {})
        token = str(session.get("session_token", ""))
        try:
            self.session_vault.store(token)
        except (OSError, ValueError) as exc:
            self.remote_login_button.setEnabled(True)
            QMessageBox.critical(self, "Сессия не сохранена", str(exc))
            return
        self.remote_session = token
        self.profile.username = str(session.get("username") or self.username.text()).casefold()
        self.profile.server_url = self.server_url.text().strip().rstrip("/")
        self.profile.certificate_fingerprint = self.fingerprint.text().strip()
        self.store.save(self.profile)
        self.password.clear()
        self.remote_login_button.setEnabled(True)
        self.refresh_connection()

    def _remote_login_failed(self, profile_id: str, message: str) -> None:
        if profile_id != self.profile.profile_id:
            return
        self.remote_login_button.setEnabled(True)
        QMessageBox.warning(self, "Интернет-вход не выполнен", message)

    def _connection_refreshed(self, result: object) -> None:
        self._profile_connection_refreshed(result)

    def _profile_connection_refreshed(self, result: object) -> None:
        payload = result if isinstance(result, dict) else {}
        profile_id = str(payload.get("profile_id") or "")
        self._profile_checks_running.discard(profile_id)
        self._profile_failures.pop(profile_id, None)
        self._profile_retry_after.pop(profile_id, None)
        profile = next(
            (item for item in self.store.list_profiles() if item.profile_id == profile_id), None
        )
        if profile is None:
            return
        status = str(payload.get("status", {}).get("status", "disconnected"))
        recovered_url = str(payload.get("server_url") or "").rstrip("/")
        recovered_fingerprint = str(payload.get("fingerprint") or "").strip()
        if recovered_url:
            profile.server_url = recovered_url
            profile.trusted_endpoints[recovered_url] = recovered_fingerprint
            while len(profile.trusted_endpoints) > 8:
                del profile.trusted_endpoints[next(iter(profile.trusted_endpoints))]
        if "fingerprint" in payload:
            profile.certificate_fingerprint = recovered_fingerprint
        if status == "reconnect_required":
            DeviceTokenVault(self.store.data_directory, profile_id).clear()
            RemoteSessionVault(self.store.data_directory, profile_id).clear()
        profile.device_status = status
        self.store.save(profile, make_active=False)
        if profile_id != self.profile.profile_id:
            if status == "trusted":
                self.store.ensure_space_drive_letters(
                    profile,
                    [str(item["id"]) for item in payload.get("spaces", []) if item.get("id")],
                    make_active=False,
                )
            self._refresh_server_selector()
            self._reconcile_drives()
            return
        self._connection_check_running = False
        self.profile.server_url = profile.server_url
        self.profile.certificate_fingerprint = profile.certificate_fingerprint
        self.profile.trusted_endpoints = profile.trusted_endpoints
        self.profile.device_status = status
        self.api = payload.get("api") if status == "trusted" else None
        if status == "reconnect_required":
            self.token = None
            self.remote_session = None
            self.server_url.setText(self.profile.server_url)
            self.fingerprint.setText(self.profile.certificate_fingerprint)
            self.status_button.setEnabled(False)
            self.forget_button.setEnabled(False)
            self.remote_login_button.setEnabled(False)
            self.audit.record(
                "client.authorization_expired",
                str(payload.get("authorization_error") or "device authorization expired"),
                severity="warning",
            )
        elif payload.get("recovered_address"):
            self.server_url.setText(self.profile.server_url)
            self.fingerprint.setText(self.profile.certificate_fingerprint)
            self.audit.record(
                "client.address_recovered",
                f"Новый адрес сервера найден автоматически: {self.profile.server_url}",
            )
        self._set_connection_state(status)
        if status == "trusted":
            self._set_spaces(payload.get("spaces", []))
            self._start_queued_transfers()
        else:
            self._set_spaces([], authoritative=False)
        self._reconcile_drives()

    def _connection_refresh_failed(self, message: str) -> None:
        self._connection_check_running = False
        self._set_connection_state("offline", message)

    def _connection_refresh_failed_for(self, profile_id: str, message: str) -> None:
        self._profile_connection_failed(profile_id, message)

    def _profile_connection_failed(self, profile_id: str, message: str) -> None:
        self._profile_checks_running.discard(profile_id)
        failures = self._profile_failures.get(profile_id, 0) + 1
        self._profile_failures[profile_id] = failures
        delay = min(60, 2 ** min(failures, 6))
        self._profile_retry_after[profile_id] = time.monotonic() + delay
        profile = next(
            (item for item in self.store.list_profiles() if item.profile_id == profile_id), None
        )
        if profile is not None:
            profile.device_status = "offline"
            self.store.save(profile, make_active=False)
        if profile_id == self.profile.profile_id:
            self.profile.device_status = "offline"
            self.api = None
            self._entries_generation += 1
            self._entries_pending = None
            self._update_space_actions()
            self._connection_refresh_failed(message)
            if failures == 1:
                self.audit.record("client.connection_failed", message, severity="warning")
        self._refresh_server_selector()
        self._reconcile_drives()

    def _connection_failed(self, message: str) -> None:
        self.connect_button.setEnabled(True)
        self.account_login_button.setEnabled(True)
        self.signup_button.setEnabled(True)
        self.google_login_button.setEnabled(True)
        self._set_connection_state("disconnected", message)
        QMessageBox.warning(self, "Подключение не выполнено", message)

    def _connection_failed_for(self, profile_id: str, message: str) -> None:
        if profile_id == self.profile.profile_id:
            self._connection_failed(message)

    def _set_connection_state(self, state: str, detail: str = "") -> None:
        if state == "trusted":
            self.connection_title.setText("Устройство подтверждено")
            self.connection_detail.setText(
                "Личное пространство доступно. Соединение восстановится автоматически."
            )
            self.sidebar_state.setText("ПОДКЛЮЧЕНО")
            self.sidebar_state.setStyleSheet("font-weight: 700; font-size: 11px; color: #43c778;")
            self.sidebar_server.setText(self.profile.server_name)
            self.nav_actions[1].setEnabled(True)
        elif state == "pending":
            self.connection_title.setText("Ожидается подтверждение администратора")
            self.connection_detail.setText(
                "Устройство зарегистрировано, но файлы останутся заблокированы до подтверждения."
            )
            self.sidebar_state.setText("ОЖИДАЕТ ПОДТВЕРЖДЕНИЯ")
            self.sidebar_state.setStyleSheet("font-weight: 700; font-size: 11px; color: #f5bd4f;")
            self.sidebar_server.setText(self.profile.server_name or "Сохранённый сервер")
            self.nav_actions[1].setEnabled(False)
        elif state == "reconnecting":
            self.connection_title.setText("Восстанавливаем соединение")
            self.connection_detail.setText("Проверяем сохранённый адрес и доступ устройства.")
            self.sidebar_state.setText("ПЕРЕПОДКЛЮЧЕНИЕ")
            self.sidebar_state.setStyleSheet("font-weight: 700; font-size: 11px; color: #f2cf8b;")
            self.sidebar_server.setText(self.profile.server_name or "Сохранённый сервер")
        elif state == "offline":
            self.connection_title.setText("Сервер временно недоступен")
            self.connection_detail.setText(detail or "Клиент повторит подключение автоматически.")
            self.sidebar_state.setText("ОФЛАЙН")
            self.sidebar_state.setStyleSheet("font-weight: 700; font-size: 11px; color: #f5bd4f;")
            self.sidebar_server.setText(self.profile.server_name or "Сохранённый сервер")
            self.nav_actions[1].setEnabled(False)
        elif state == "reconnect_required":
            self.connection_title.setText("Нужно подключить устройство заново")
            self.connection_detail.setText(
                detail
                or "Сервер доступен, но сохранённый доступ больше недействителен. "
                "Введите новый пятиминутный код из Server Manager."
            )
            self.sidebar_state.setText("НУЖНО ПОДКЛЮЧЕНИЕ")
            self.sidebar_state.setStyleSheet("font-weight: 700; font-size: 11px; color: #f05a62;")
            self.sidebar_server.setText(self.profile.server_name or "Сохранённый сервер")
            self.nav_actions[1].setEnabled(False)
        else:
            self.connection_title.setText("Клиент не подключён")
            if detail:
                self.connection_detail.setText(detail)
            self.sidebar_state.setText("НЕ ПОДКЛЮЧЕНО")
            self.sidebar_state.setStyleSheet("font-weight: 700; font-size: 11px; color: #949ca8;")
            self.sidebar_server.setText("Войдите, чтобы открыть файлы")
            self.nav_actions[1].setEnabled(False)

    def forget_connection(self) -> None:
        response = QMessageBox.question(
            self,
            "Забыть подключение?",
            "Локальный токен будет удалён. Администратору всё равно следует отозвать устройство на сервере.",
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        current_server = self.profile.server_url.rstrip("/")
        for transfer in self.transfer_store.list():
            if transfer.server_url.rstrip("/") == current_server and transfer.status in {
                "queued",
                "running",
            }:
                self.transfer_store.set_status(
                    transfer.id,
                    "paused",
                    "Подключение удалено — продолжение приостановлено",
                )
        self.vault.clear()
        self.drive_manager.stop(self.profile.profile_id)
        self.session_vault.clear()
        self.account_vault.clear()
        self.token = None
        self.remote_session = None
        self.api = None
        self.profile.device_id = ""
        self.profile.device_status = "disconnected"
        self.profile.last_space_id = ""
        self.store.save(self.profile)
        self._set_spaces([])
        self._set_connection_state("disconnected")
        self.status_button.setEnabled(False)
        self.forget_button.setEnabled(False)

    def _set_spaces(self, spaces: list[dict[str, Any]], *, authoritative: bool = True) -> None:
        previous_selection = str(self.space_selector.currentData() or "")
        self.spaces = spaces
        if authoritative:
            self.profile = self.store.ensure_space_drive_letters(
                self.profile,
                [str(item.get("id")) for item in spaces if item.get("id")],
            )
        previous = self.profile.last_space_id
        self.space_selector.blockSignals(True)
        self.space_selector.clear()
        selected = 0
        for index, space in enumerate(spaces):
            self.space_selector.addItem(space.get("name", "Пространство"), space.get("id"))
            if space.get("id") == previous:
                selected = index
        self.space_selector.setCurrentIndex(selected if spaces else -1)
        self.space_selector.blockSignals(False)
        if spaces:
            selected_space = str(self.space_selector.itemData(selected) or "")
            if selected_space and self.profile.last_space_id != selected_space:
                self.profile.last_space_id = selected_space
                self.store.save(self.profile)
            if selected_space != previous_selection:
                self.current_directory = ""
            self._update_space_actions()
            self.refresh_entries()
        else:
            self._entries_generation += 1
            self._entries_pending = None
            self.current_directory = ""
            self._update_space_actions()
            self._render_entries([])

    def _space_changed(self) -> None:
        space_id = self.space_selector.currentData()
        if not space_id:
            return
        self.profile.last_space_id = str(space_id)
        self.store.save(self.profile)
        self.drive_letter_selector.blockSignals(True)
        letter = self.profile.drive_letters.get(str(space_id), self.profile.drive_letter)
        self.drive_letter_selector.setCurrentIndex(
            max(0, self.drive_letter_selector.findData(letter))
        )
        self.drive_letter_selector.blockSignals(False)
        self.current_directory = ""
        self._update_space_actions()
        self.refresh_entries()
        self._reconcile_drives()

    def _update_space_actions(self) -> None:
        space_id = str(self.space_selector.currentData() or "")
        space = next((item for item in self.spaces if str(item.get("id")) == space_id), {})
        self.upload_button.setEnabled(self.api is not None and bool(space.get("can_upload", False)))
        self.delete_file_button.setEnabled(
            self.api is not None and bool(space.get("can_delete", False))
        )
        self.share_file_button.setEnabled(
            self.api is not None and bool(space.get("can_share", False))
        )

    def refresh_entries(self) -> None:
        if not self.api or not self.space_selector.currentData():
            return
        space_id = str(self.space_selector.currentData())
        directory = self.current_directory
        profile_id = self.profile.profile_id
        request_key = (profile_id, space_id, directory)
        if self._entries_pending == request_key:
            return
        self._entries_pending = request_key
        self._entries_generation += 1
        generation = self._entries_generation

        def still_current() -> bool:
            return (
                generation == self._entries_generation
                and profile_id == self.profile.profile_id
                and space_id == str(self.space_selector.currentData() or "")
                and directory == self.current_directory
            )

        def loaded(result: object) -> None:
            if generation == self._entries_generation and self._entries_pending == request_key:
                self._entries_pending = None
            if still_current():
                self._render_entries(result)

        def failed(message: str) -> None:
            if generation == self._entries_generation and self._entries_pending == request_key:
                self._entries_pending = None
            if still_current():
                self._files_error("Не удалось обновить файлы", message)

        if self.path_label.text() != "/" + directory:
            self._render_entries([])
        self.path_label.setText("/" + directory)
        self.up_button.setEnabled(bool(directory))
        self._start_task(
            self.api.list_entries,
            loaded,
            failed,
            space_id,
            directory,
        )

    def _render_entries(self, result: object) -> None:
        selected_name = (self.selected_entry() or {}).get("name")
        vertical = self.files_table.verticalScrollBar()
        horizontal = self.files_table.horizontalScrollBar()
        scroll_position = (vertical.value(), horizontal.value())
        self.entries = result if isinstance(result, list) else []
        self.files_table.clearSelection()
        self.files_table.setCurrentCell(-1, -1)
        self.files_empty.setVisible(not self.entries)
        self.files_table.setRowCount(len(self.entries))
        for row, entry in enumerate(self.entries):
            name = QTableWidgetItem(str(entry.get("name", "")))
            name.setData(Qt.ItemDataRole.UserRole, entry)
            kind = "Папка" if entry.get("type") == "directory" else "Файл"
            size = "—" if kind == "Папка" else format_bytes(int(entry.get("size_bytes", 0)))
            modified = str(entry.get("modified_at", "—"))
            self.files_table.setItem(row, 0, name)
            self.files_table.setItem(row, 1, QTableWidgetItem(kind))
            self.files_table.setItem(row, 2, QTableWidgetItem(size))
            self.files_table.setItem(row, 3, QTableWidgetItem(modified))
            share = QPushButton("↗ Ссылка")
            share.setEnabled(
                entry.get("type") == "file" and bool(self._current_space().get("can_share", False))
            )
            share.clicked.connect(lambda _checked=False, item=entry: self.share_selected(item))
            self.files_table.setCellWidget(row, 4, share)
            if entry.get("name") == selected_name:
                self.files_table.setCurrentCell(row, 0)
        vertical.setValue(scroll_position[0])
        horizontal.setValue(scroll_position[1])

    def selected_entry(self) -> dict[str, Any] | None:
        row = self.files_table.currentRow()
        if row < 0:
            return None
        item = self.files_table.item(row, 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _current_space(self) -> dict[str, Any]:
        space_id = str(self.space_selector.currentData() or "")
        return next((item for item in self.spaces if str(item.get("id")) == space_id), {})

    def _save_cache_limit(self) -> None:
        value = self.cache_limit_selector.value()
        if self.profile.cache_limit_gib == value:
            return
        self.profile.cache_limit_gib = value
        self.store.save(self.profile)
        self._reconcile_drives()

    def share_selected(self, entry: dict[str, Any] | None = None) -> None:
        selected = entry or self.selected_entry()
        if not self.api or not selected or not self.space_selector.currentData():
            QMessageBox.information(self, "Нет файла", "Выберите файл или папку.")
            return
        logical_path = self._join_logical(self.current_directory, str(selected["name"]))
        kind = str(selected.get("type", "file"))
        if kind != "file":
            QMessageBox.information(
                self,
                "Выберите файл",
                "В этой beta-версии публичные ссылки создаются для отдельных файлов.",
            )
            return

        def ready(result: object) -> None:
            if not isinstance(result, dict):
                self._files_error("Ссылка не создана", "Сервер вернул некорректный ответ.")
                return
            link = str(result.get("url") or "")
            if not link:
                path = str(result.get("page_url_path") or result.get("url_path") or "")
                link = self.profile.server_url.rstrip("/") + path
            dialog = QDialog(self)
            dialog.setWindowTitle("Ссылка на файл")
            dialog.setMinimumWidth(620)
            box = QVBoxLayout(dialog)
            box.addWidget(
                QLabel("По ссылке виден только выбранный объект. Срок действия — 7 дней.")
            )
            field = QLineEdit(link)
            field.setReadOnly(True)
            field.selectAll()
            box.addWidget(field)
            buttons = QHBoxLayout()
            copy = QPushButton("Копировать ссылку")
            copy.setProperty("primary", True)
            copy.clicked.connect(lambda: QApplication.clipboard().setText(link))
            close = QPushButton("Готово")
            close.clicked.connect(dialog.accept)
            buttons.addStretch()
            buttons.addWidget(copy)
            buttons.addWidget(close)
            box.addLayout(buttons)
            dialog.exec()

        self._start_task(
            self.api.create_share,
            ready,
            lambda message: self._files_error("Ссылка не создана", message),
            str(self.space_selector.currentData()),
            logical_path,
            kind,
        )

    def open_selected(self) -> None:
        entry = self.selected_entry()
        if not entry:
            return
        if entry.get("type") == "directory":
            self.current_directory = self._join_logical(self.current_directory, entry["name"])
            self.refresh_entries()
        else:
            self.download_selected(open_after=True)

    def go_up(self) -> None:
        if not self.current_directory:
            return
        parent = PurePosixPath(self.current_directory).parent
        self.current_directory = "" if str(parent) == "." else parent.as_posix()
        self.refresh_entries()

    def choose_upload(self) -> None:
        if not self.api or not self.space_selector.currentData():
            QMessageBox.information(self, "Нет подключения", "Сначала подключитесь к серверу.")
            return
        selected, _ = QFileDialog.getOpenFileName(self, "Выберите файл")
        if not selected:
            return
        source = Path(selected)
        logical = self._join_logical(self.current_directory, source.name)
        self.transfer_store.queue_upload(
            self.profile.server_url,
            str(self.space_selector.currentData()),
            logical,
            source,
        )
        self._refresh_transfer_cards()
        self._start_queued_transfers()
        self._show_page(self.transfers_page)

    def download_selected(self, open_after: bool = False) -> None:
        entry = self.selected_entry()
        if not entry or entry.get("type") != "file" or not self.api:
            return
        logical = self._join_logical(self.current_directory, entry["name"])
        root = Path(self.profile.download_directory)
        destination = root.joinpath(*PurePosixPath(logical).parts)
        transfer = self.transfer_store.queue_download(
            self.profile.server_url,
            str(self.space_selector.currentData()),
            logical,
            destination,
            total_bytes=int(entry.get("size_bytes", 0)),
            expected_sha256=str(entry.get("sha256", "")),
        )
        if open_after or self.profile.open_downloads_automatically:
            self._open_after_transfer_ids.add(transfer.id)
        self._refresh_transfer_cards()
        self._start_queued_transfers()
        self._show_page(self.transfers_page)

    def delete_selected(self) -> None:
        entry = self.selected_entry()
        if not entry or entry.get("type") != "file" or not self.api:
            return
        logical = self._join_logical(self.current_directory, entry["name"])
        self.files_status.setText(f"Перемещаем «{entry['name']}» в серверную корзину…")
        self._start_task(
            self.api.delete_file,
            lambda result: self._file_deleted(entry["name"]),
            lambda message: self._files_error("Файл не удалён", message),
            str(self.space_selector.currentData()),
            logical,
        )

    def _file_deleted(self, name: str) -> None:
        self.files_status.setText(f"«{name}» перемещён в корзину")
        self.refresh_entries()

    def _transfer_tick(self) -> None:
        self._refresh_transfer_cards()
        self._start_queued_transfers()

    def _start_queued_transfers(self) -> None:
        if not self.token or self.profile.device_status != "trusted":
            return
        available_slots = max(0, 2 - len(self._active_transfer_ids))
        if not available_slots:
            return
        current_server = self.profile.server_url.rstrip("/")
        now = time.monotonic()
        for transfer in self.transfer_store.queued(limit=20):
            if available_slots <= 0:
                break
            if transfer.id in self._active_transfer_ids:
                continue
            if self._transfer_retry_after.get(transfer.id, 0) > now:
                continue
            if transfer.server_url.rstrip("/") not in {
                current_server,
                *self.profile.trusted_endpoints,
            }:
                self.transfer_store.set_status(
                    transfer.id,
                    "paused",
                    "Передача относится к другому серверу",
                )
                continue
            self.transfer_store.set_status(transfer.id, "running")
            self._active_transfer_ids.add(transfer.id)
            available_slots -= 1
            self._start_task(
                self._run_transfer,
                self._transfer_finished,
                lambda message, transfer_id=transfer.id: self._unexpected_transfer_failure(
                    transfer_id, message
                ),
                transfer.id,
            )

    def _run_transfer(self, transfer_id: str) -> dict[str, object]:
        transfer = self.transfer_store.get(transfer_id)
        token = self.token
        if not token:
            self.transfer_store.set_status(transfer_id, "paused", "Нет подключения")
            return {"id": transfer_id, "network_error": False}
        api = ClientApi(
            self.profile.server_url
            if transfer.server_url.rstrip("/")
            in {self.profile.server_url.rstrip("/"), *self.profile.trusted_endpoints}
            else transfer.server_url,
            token=token,
            certificate_fingerprint=self.profile.certificate_fingerprint,
            remote_session=self.remote_session,
        )
        try:
            if transfer.kind == "upload":
                self._run_upload_transfer(api, transfer)
            else:
                self._run_download_transfer(api, transfer)
            return {"id": transfer_id, "network_error": False}
        except TransferInterrupted:
            current = self.transfer_store.get(transfer_id)
            if current.status == "running":
                self.transfer_store.set_status(transfer_id, "paused", "Приостановлено")
            elif current.status == "cancelled":
                self._cleanup_cancelled_transfer(api, current)
            return {"id": transfer_id, "network_error": False}
        except CertificateMismatch as exc:
            self.transfer_store.set_status(
                transfer_id,
                "failed",
                f"Сертификат сервера не совпадает: {exc}",
            )
            return {"id": transfer_id, "network_error": False}
        except ClientConnectionError as exc:
            self.transfer_store.set_status(
                transfer_id,
                "queued",
                f"Ожидание сети: {exc}",
            )
            return {"id": transfer_id, "network_error": True}
        except ClientApiError as exc:
            retryable = exc.status_code in {408, 429, 502, 503, 504}
            self.transfer_store.set_status(
                transfer_id, "queued" if retryable else "failed", str(exc)
            )
            return {"id": transfer_id, "network_error": retryable, "retry_after": exc.retry_after}
        except (OSError, ValueError, KeyError) as exc:
            self.transfer_store.set_status(transfer_id, "failed", str(exc))
            return {"id": transfer_id, "network_error": False}
        finally:
            api.close()

    def _run_upload_transfer(self, api: ClientApi, transfer: TransferRecord) -> None:
        source = Path(transfer.local_path)
        stat = source.stat()
        if stat.st_size != transfer.total_bytes or stat.st_mtime_ns != transfer.source_mtime_ns:
            raise ValueError("Исходный файл изменён после добавления в очередь")

        upload_id = transfer.remote_session_id
        status: dict[str, Any] | None = None
        if upload_id:
            try:
                status = api.resumable_upload_status(upload_id)
            except ClientApiError as exc:
                if exc.status_code != 404:
                    raise
                upload_id = ""

        if not upload_id:
            expected_sha256 = self._sha256_file(source, transfer.id)
            self.transfer_store.set_expected_sha256(transfer.id, expected_sha256)
            status = api.create_resumable_upload(
                transfer.space_id,
                transfer.logical_path,
                transfer.total_bytes,
                sha256=expected_sha256,
            )
            upload_id = str(status["id"])
            self.transfer_store.update_progress(
                transfer.id,
                int(status.get("received_bytes", 0)),
                remote_session_id=upload_id,
            )

        assert status is not None
        if status.get("status") == "completed":
            self.transfer_store.update_progress(transfer.id, transfer.total_bytes)
            self.transfer_store.set_status(transfer.id, "completed")
            return

        offset = int(status.get("received_bytes", 0))
        if not 0 <= offset <= transfer.total_bytes:
            raise ValueError("Сервер сообщил неверное смещение загрузки")
        self.transfer_store.update_progress(transfer.id, offset, remote_session_id=upload_id)
        # Old servers keep the original 4 MiB behaviour. New servers advertise
        # their bounded maximum; do not trust an arbitrary remote allocation.
        advertised = status.get("max_chunk_bytes")
        chunk_bytes = (
            min(32 * 1024**2, advertised)
            if type(advertised) is int and advertised >= 256 * 1024
            else 4 * 1024**2
        )
        with source.open("rb") as handle:
            handle.seek(offset)
            while offset < transfer.total_bytes:
                if not self._transfer_should_continue(transfer.id):
                    raise TransferInterrupted("transfer paused")
                chunk = handle.read(min(chunk_bytes, transfer.total_bytes - offset))
                if not chunk:
                    raise OSError("Не удалось прочитать исходный файл")
                status = api.append_resumable_upload(upload_id, offset, chunk)
                acknowledged = int(status.get("received_bytes", offset + len(chunk)))
                if acknowledged != offset + len(chunk):
                    raise ValueError("Сервер подтвердил неверное смещение загрузки")
                offset = acknowledged
                self.transfer_store.update_progress(transfer.id, offset)
        api.complete_resumable_upload(
            upload_id,
            should_continue=lambda: self._transfer_should_continue(transfer.id),
        )
        self.transfer_store.update_progress(transfer.id, transfer.total_bytes)
        self.transfer_store.set_status(transfer.id, "completed")

    def _run_download_transfer(self, api: ClientApi, transfer: TransferRecord) -> None:
        last_bytes = 0
        last_update = time.monotonic()

        def progress(done: int, total: int) -> None:
            nonlocal last_bytes, last_update
            now = time.monotonic()
            if done - last_bytes >= 16 * 1024**2 or now - last_update >= 0.5:
                self.transfer_store.update_progress(transfer.id, done, total_bytes=total)
                last_bytes, last_update = done, now

        destination = api.download_file(
            transfer.space_id,
            transfer.logical_path,
            Path(transfer.local_path),
            expected_sha256=transfer.expected_sha256,
            should_continue=lambda: self._transfer_should_continue(transfer.id),
            progress=progress,
        )
        completed_size = destination.stat().st_size
        self.transfer_store.update_progress(
            transfer.id,
            completed_size,
            total_bytes=completed_size,
        )
        self.transfer_store.set_status(transfer.id, "completed")

    def _transfer_should_continue(self, transfer_id: str) -> bool:
        try:
            return self.transfer_store.get(transfer_id).status == "running"
        except KeyError:
            return False

    def _sha256_file(self, source: Path, transfer_id: str) -> str:
        digest = hashlib.sha256()
        with source.open("rb") as handle:
            while chunk := handle.read(4 * 1024 * 1024):
                if not self._transfer_should_continue(transfer_id):
                    raise TransferInterrupted("transfer paused")
                digest.update(chunk)
        return digest.hexdigest()

    def _cleanup_cancelled_transfer(self, api: ClientApi, transfer: TransferRecord) -> None:
        if transfer.kind == "upload" and transfer.remote_session_id:
            try:
                api.cancel_resumable_upload(transfer.remote_session_id)
            except (ClientApiError, ClientConnectionError):
                pass
        elif transfer.kind == "download":
            destination = Path(transfer.local_path)
            destination.with_name(destination.name + ".part").unlink(missing_ok=True)

    def _transfer_finished(self, result: object) -> None:
        payload = result if isinstance(result, dict) else {}
        transfer_id = str(payload.get("id", ""))
        self._active_transfer_ids.discard(transfer_id)
        if payload.get("network_error"):
            attempt = self._transfer_retry_attempts.get(transfer_id, 0) + 1
            self._transfer_retry_attempts[transfer_id] = attempt
            self._transfer_retry_after[transfer_id] = time.monotonic() + retry_delay(
                attempt, payload.get("retry_after")
            )
        else:
            self._transfer_retry_after.pop(transfer_id, None)
            self._transfer_retry_attempts.pop(transfer_id, None)
        try:
            transfer = self.transfer_store.get(transfer_id)
        except KeyError:
            transfer = None
        if transfer and transfer.status == "completed":
            if transfer.kind == "upload":
                self.refresh_entries()
                indexed = self.offline_store.find(
                    transfer.server_url,
                    transfer.space_id,
                    transfer.logical_path,
                )
                if indexed and Path(transfer.local_path).is_file():
                    self.offline_store.mark_synced(
                        transfer.server_url,
                        transfer.space_id,
                        transfer.logical_path,
                        Path(transfer.local_path),
                        transfer.expected_sha256,
                        transfer.total_bytes,
                    )
            elif Path(transfer.local_path).is_file():
                self.offline_store.mark_synced(
                    transfer.server_url,
                    transfer.space_id,
                    transfer.logical_path,
                    Path(transfer.local_path),
                    transfer.expected_sha256,
                    Path(transfer.local_path).stat().st_size,
                )
            self._render_offline_records(self.offline_store.list())
            if transfer_id in self._open_after_transfer_ids:
                self._open_after_transfer_ids.discard(transfer_id)
                QDesktopServices.openUrl(QUrl.fromLocalFile(transfer.local_path))
        self._refresh_transfer_cards()
        self._start_queued_transfers()

    def _unexpected_transfer_failure(self, transfer_id: str, message: str) -> None:
        self._active_transfer_ids.discard(transfer_id)
        try:
            self.transfer_store.set_status(transfer_id, "failed", message)
        except KeyError:
            pass
        self._refresh_transfer_cards()
        self._start_queued_transfers()

    def _pause_transfer(self, transfer_id: str) -> None:
        transfer = self.transfer_store.get(transfer_id)
        if transfer.status in {"queued", "running"}:
            self.transfer_store.set_status(transfer_id, "paused", "Приостановлено")
            self._refresh_transfer_cards()

    def _resume_transfer(self, transfer_id: str) -> None:
        transfer = self.transfer_store.get(transfer_id)
        if transfer.status in {"paused", "failed"}:
            self.transfer_store.set_status(transfer_id, "queued")
            self._transfer_retry_after.pop(transfer_id, None)
            self._transfer_retry_attempts.pop(transfer_id, None)
            self._refresh_transfer_cards()
            self._start_queued_transfers()

    def _cancel_transfer(self, transfer_id: str) -> None:
        transfer = self.transfer_store.get(transfer_id)
        if transfer.status not in {"completed", "cancelled"}:
            self.transfer_store.set_status(transfer_id, "cancelled", "Отменено")
            profile = next(
                (
                    item
                    for item in self.store.list_profiles()
                    if item.server_url.rstrip("/") == transfer.server_url.rstrip("/")
                ),
                None,
            )
            token = (
                DeviceTokenVault(self.store.data_directory, profile.profile_id).load()
                if profile is not None
                else None
            )
            if transfer_id not in self._active_transfer_ids and token and profile is not None:
                api = ClientApi(
                    transfer.server_url,
                    token=token,
                    certificate_fingerprint=profile.certificate_fingerprint,
                    remote_session=RemoteSessionVault(
                        self.store.data_directory, profile.profile_id
                    ).load(),
                )
                self._start_task(
                    self._cleanup_cancelled_transfer,
                    lambda _result: self._refresh_transfer_cards(),
                    lambda _message: self._refresh_transfer_cards(),
                    api,
                    self.transfer_store.get(transfer_id),
                )
            self._refresh_transfer_cards()

    def _open_transfer(self, transfer_id: str) -> None:
        transfer = self.transfer_store.get(transfer_id)
        path = Path(transfer.local_path)
        if path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _clear_finished_transfers(self) -> None:
        self.transfer_store.clear_finished()
        self._refresh_transfer_cards()

    def _refresh_transfer_cards(self) -> None:
        transfers = self.transfer_store.list()
        identifiers = [transfer.id for transfer in transfers]
        if identifiers != list(self._transfer_widgets):
            clear_layout(self.transfer_rows)
            self._transfer_widgets.clear()
            if not transfers:
                empty = QLabel("Здесь появятся загрузки на сервер и скачивания на компьютер.")
                empty.setProperty("muted", True)
                self.transfer_rows.addWidget(empty)
            for transfer in transfers:
                self._add_transfer_card(transfer)
        for transfer in transfers:
            self._update_transfer_card(transfer)

        active = sum(transfer.status == "running" for transfer in transfers)
        waiting = sum(transfer.status in {"queued", "paused", "failed"} for transfer in transfers)
        completed = sum(transfer.status == "completed" for transfer in transfers)
        if transfers:
            self.transfer_summary.setText(
                f"Активно: {active}  ·  ожидают: {waiting}  ·  завершено: {completed}"
            )
        else:
            self.transfer_summary.setText("Очередь пуста")

    def _add_transfer_card(self, transfer: TransferRecord) -> None:
        card = QFrame()
        card.setProperty("card", True)
        layout = QVBoxLayout(card)
        direction = "На сервер" if transfer.kind == "upload" else "На компьютер"
        title = QLabel(f"{direction}: {PurePosixPath(transfer.logical_path).name}")
        title.setStyleSheet("font-weight: 700;")
        detail = QLabel(transfer.logical_path)
        detail.setProperty("muted", True)
        state = QLabel()
        progress = QProgressBar()
        progress.setRange(0, 100)
        controls = QHBoxLayout()
        pause = QPushButton("Пауза")
        resume = QPushButton("Продолжить")
        cancel = QPushButton("Отменить")
        open_button = QPushButton("Открыть")
        pause.clicked.connect(
            lambda _checked=False, transfer_id=transfer.id: self._pause_transfer(transfer_id)
        )
        resume.clicked.connect(
            lambda _checked=False, transfer_id=transfer.id: self._resume_transfer(transfer_id)
        )
        cancel.clicked.connect(
            lambda _checked=False, transfer_id=transfer.id: self._cancel_transfer(transfer_id)
        )
        open_button.clicked.connect(
            lambda _checked=False, transfer_id=transfer.id: self._open_transfer(transfer_id)
        )
        controls.addWidget(pause)
        controls.addWidget(resume)
        controls.addWidget(cancel)
        controls.addWidget(open_button)
        controls.addStretch()
        layout.addWidget(title)
        layout.addWidget(detail)
        layout.addWidget(state)
        layout.addWidget(progress)
        layout.addLayout(controls)
        self.transfer_rows.addWidget(card)
        self._transfer_widgets[transfer.id] = {
            "state": state,
            "progress": progress,
            "pause": pause,
            "resume": resume,
            "cancel": cancel,
            "open": open_button,
        }

    def _update_transfer_card(self, transfer: TransferRecord) -> None:
        widgets = self._transfer_widgets.get(transfer.id)
        if not widgets:
            return
        state = widgets["state"]
        progress = widgets["progress"]
        labels = {
            "queued": "В очереди",
            "running": "Передача",
            "paused": "Приостановлено",
            "completed": "Завершено",
            "failed": "Ошибка",
            "cancelled": "Отменено",
        }
        if (
            transfer.status == "running"
            and transfer.direction == "upload"
            and transfer.transferred_bytes == transfer.total_bytes
        ):
            labels["running"] = "Проверка файла на сервере"
        detail = (
            f"{format_bytes(transfer.transferred_bytes)} из {format_bytes(transfer.total_bytes)}"
        )
        if transfer.error:
            detail += f" · {transfer.error}"
        state.setText(f"{labels[transfer.status]} · {detail}")
        percent = (
            round(transfer.transferred_bytes / transfer.total_bytes * 100)
            if transfer.total_bytes
            else (100 if transfer.status == "completed" else 0)
        )
        progress.setValue(max(0, min(100, percent)))
        widgets["pause"].setVisible(transfer.status == "running")
        widgets["resume"].setVisible(transfer.status in {"paused", "failed"})
        widgets["cancel"].setVisible(transfer.status in {"queued", "running", "paused", "failed"})
        widgets["open"].setVisible(
            transfer.kind == "download"
            and transfer.status == "completed"
            and Path(transfer.local_path).exists()
        )

    def choose_cache_directory(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self,
            "Каталог офлайн-файлов",
            self.profile.download_directory,
        )
        if not selected:
            return
        self.profile.download_directory = str(Path(selected).resolve())
        self.cache_path.setText(self.profile.download_directory)
        self.store.save(self.profile)

    def open_cache_directory(self) -> None:
        directory = Path(self.profile.download_directory)
        directory.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def integrate_offline_directory(self) -> None:
        try:
            result = integrate_file_manager(Path(self.profile.download_directory))
        except OSError as exc:
            self.integration_status.setText(f"Интеграция не выполнена: {exc}")
            QMessageBox.warning(self, "Интеграция не выполнена", str(exc))
            return
        self.integration_status.setText(result.detail)

    def _autostart_toggled(self, enabled: bool) -> None:
        try:
            set_autostart(enabled)
        except OSError as exc:
            self.autostart_checkbox.blockSignals(True)
            self.autostart_checkbox.setChecked(not enabled)
            self.autostart_checkbox.blockSignals(False)
            QMessageBox.warning(self, "Автозапуск не изменён", str(exc))

    def _close_to_tray_toggled(self, enabled: bool) -> None:
        self.profile.close_to_tray = enabled
        self.store.save(self.profile)

    def _auto_open_downloads_toggled(self, enabled: bool) -> None:
        self.profile.open_downloads_automatically = enabled
        self.store.save(self.profile)

    def open_logs_directory(self) -> None:
        directory = self.audit.path.parent
        directory.mkdir(parents=True, exist_ok=True)
        self.audit.record("client.logs.opened", "Открыта папка журналов клиента")
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def _drive_settings_changed(self) -> None:
        self.profile.drive_enabled = self.drive_enabled_checkbox.isChecked()
        selected = str(self.drive_letter_selector.currentData() or "S")
        space_id = str(self.space_selector.currentData() or self.profile.last_space_id)
        if space_id:
            for profile in self.store.list_profiles():
                if profile.profile_id == self.profile.profile_id:
                    continue
                if selected in profile.drive_letters.values():
                    QMessageBox.warning(
                        self,
                        "Буква уже занята",
                        "Эта буква назначена другому пространству Cloud Storage.",
                    )
                    return
            if any(
                letter == selected and existing_space != space_id
                for existing_space, letter in self.profile.drive_letters.items()
            ):
                QMessageBox.warning(
                    self,
                    "Буква уже занята",
                    "Эта буква назначена другому пространству этого сервера.",
                )
                return
            self.profile.drive_letters[space_id] = selected
        self.profile.drive_letter = selected
        self.drive_letter_selector.setEnabled(
            platform.system() == "Windows" and self.profile.drive_enabled
        )
        try:
            self.store.save(self.profile)
        except ValueError as exc:
            QMessageBox.warning(self, "Диск не настроен", str(exc))
            return
        self._reconcile_drives()

    def _reconcile_drives(self) -> None:
        if platform.system() != "Windows":
            self.drive_status.setText("Диски с буквами поддерживаются только в Windows.")
            self.drive_open_button.setEnabled(False)
            return
        # Each allowed logical space receives its own helper and drive letter.
        statuses = self.drive_manager.reconcile(self.store.list_profiles())
        status = statuses.get(self.profile.profile_id)
        if status is None:
            self.drive_status.setText("Диск отключён в настройках.")
            self.drive_open_button.setEnabled(False)
            return
        labels = {
            "ready": "Подключён",
            "starting": "Запускается",
            "offline": "Сервер недоступен",
            "error": "Ошибка",
            "stopped": "Отключён",
        }
        label = labels.get(status.state, status.state)
        detail = f" · {status.detail}" if status.detail else ""
        self.drive_status.setText(f"{status.drive_letter}: · {label}{detail}")
        self.drive_open_button.setEnabled(status.state == "ready")

    def open_windows_drive(self) -> None:
        space_id = str(self.space_selector.currentData() or self.profile.last_space_id)
        letter = (
            self.profile.drive_letters.get(space_id, self.profile.drive_letter).upper().rstrip(":")
        )
        if not wait_for_drive(letter, timeout_seconds=1):
            QMessageBox.information(
                self,
                "Диск ещё не готов",
                "Подключение ещё запускается или сервер недоступен.",
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(f"{letter}:\\"))

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.close_to_tray_checkbox.setEnabled(False)
            return
        app = QApplication.instance()
        if app is not None:
            app.setQuitOnLastWindowClosed(False)
        tray = QSystemTrayIcon(create_app_icon(), self)
        tray.setToolTip("Cloud Storage Client")
        menu = QMenu(self)
        show_action = QAction("Открыть Cloud Storage", self)
        show_action.triggered.connect(self._show_from_tray)
        pause_action = QAction("Приостановить передачи", self)
        pause_action.triggered.connect(self._pause_all_transfers)
        resume_action = QAction("Продолжить передачи", self)
        resume_action.triggered.connect(self._resume_all_transfers)
        open_cache_action = QAction("Открыть офлайн-каталог", self)
        open_cache_action.triggered.connect(self.open_cache_directory)
        quit_action = QAction("Выйти", self)
        quit_action.triggered.connect(self._quit_from_tray)
        menu.addAction(show_action)
        menu.addSeparator()
        menu.addAction(pause_action)
        menu.addAction(resume_action)
        menu.addAction(open_cache_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        tray.setContextMenu(menu)
        tray.activated.connect(self._tray_activated)
        tray.show()
        self.tray_menu = menu
        self.tray_icon = tray

    def _tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in {
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        }:
            self._show_from_tray()

    def _show_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _pause_all_transfers(self) -> None:
        for transfer in self.transfer_store.list():
            if transfer.status in {"queued", "running"}:
                self.transfer_store.set_status(transfer.id, "paused", "Приостановлено")
        self._refresh_transfer_cards()

    def _resume_all_transfers(self) -> None:
        for transfer in self.transfer_store.list():
            if transfer.status == "paused":
                self.transfer_store.set_status(transfer.id, "queued")
        self._refresh_transfer_cards()
        self._start_queued_transfers()

    def _quit_from_tray(self) -> None:
        self._lifecycle_event("quit_requested_from_tray")
        self._quit_requested = True
        self._prepare_shutdown()
        if self.tray_icon is not None:
            self.tray_icon.hide()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def refresh_offline_index(self) -> None:
        if self._offline_scan_running:
            return
        self._offline_scan_running = True
        self.offline_refresh_button.setEnabled(False)
        self.offline_summary.setText("Проверяем локальные и серверные версии…")
        self._start_task(
            self._scan_offline_index,
            self._offline_scan_finished,
            self._offline_scan_failed,
        )

    def _scan_offline_index(self) -> list[OfflineRecord]:
        records = self.offline_store.list()
        for record in records:
            self.offline_store.scan_local(record.id)
        if not self.token or self.profile.device_status != "trusted":
            return self.offline_store.list()

        current_server = self.profile.server_url.rstrip("/")
        relevant = [record for record in records if record.server_url == current_server]
        if not relevant:
            return self.offline_store.list()
        api = ClientApi(
            current_server,
            token=self.token,
            certificate_fingerprint=self.profile.certificate_fingerprint,
            remote_session=self.remote_session,
        )
        groups: dict[tuple[str, str], list[OfflineRecord]] = {}
        for record in relevant:
            logical = PurePosixPath(record.logical_path)
            parent = "" if str(logical.parent) == "." else logical.parent.as_posix()
            groups.setdefault((record.space_id, parent), []).append(record)
        for (space_id, parent), grouped_records in groups.items():
            entries = {
                str(entry.get("name", "")): entry
                for entry in api.list_entries(space_id, parent)
                if entry.get("type") == "file"
            }
            for record in grouped_records:
                entry = entries.get(PurePosixPath(record.logical_path).name)
                self.offline_store.apply_remote_state(
                    record.id,
                    exists=entry is not None,
                    sha256=str(entry.get("sha256", "")) if entry else "",
                    size_bytes=int(entry.get("size_bytes", 0)) if entry else 0,
                )
        return self.offline_store.list()

    def _offline_scan_finished(self, result: object) -> None:
        self._offline_scan_running = False
        self.offline_refresh_button.setEnabled(True)
        records = result if isinstance(result, list) else self.offline_store.list()
        self._render_offline_records(records)

    def _offline_scan_failed(self, message: str) -> None:
        self._offline_scan_running = False
        self.offline_refresh_button.setEnabled(True)
        self._render_offline_records(self.offline_store.list())
        self.offline_summary.setText(
            f"Локальные изменения проверены · сервер недоступен: {message}"
        )

    def _render_offline_records(self, records: list[OfflineRecord]) -> None:
        selected_id = self._selected_offline_id()
        labels = {
            "current": "Актуален",
            "local_changed": "Изменён на компьютере",
            "remote_changed": "Изменён на сервере",
            "conflict": "Конфликт версий",
            "local_missing": "Нет локальной копии",
            "remote_missing": "Удалён на сервере",
            "missing_both": "Файл отсутствует",
            "error": "Ошибка проверки",
        }
        self.offline_table.setRowCount(len(records))
        selected_row = -1
        for row, record in enumerate(records):
            name = QTableWidgetItem(record.logical_path)
            name.setData(Qt.ItemDataRole.UserRole, record.id)
            self.offline_table.setItem(row, 0, name)
            self.offline_table.setItem(
                row, 1, QTableWidgetItem(labels.get(record.status, record.status))
            )
            self.offline_table.setItem(row, 2, QTableWidgetItem(format_bytes(record.size_bytes)))
            self.offline_table.setItem(
                row, 3, QTableWidgetItem(self._server_name(record.server_url))
            )
            if record.id == selected_id:
                selected_row = row
        if selected_row >= 0:
            self.offline_table.selectRow(selected_row)
        counts = {
            status: sum(record.status == status for record in records)
            for status in {"local_changed", "remote_changed", "conflict"}
        }
        if records:
            self.offline_summary.setText(
                f"Файлов: {len(records)}  ·  локальных изменений: {counts['local_changed']}  ·  "
                f"серверных: {counts['remote_changed']}  ·  конфликтов: {counts['conflict']}"
            )
        else:
            self.offline_summary.setText("Индекс офлайн-файлов пуст")
        self._update_offline_actions()

    def _selected_offline_id(self) -> str:
        row = self.offline_table.currentRow()
        item = self.offline_table.item(row, 0) if row >= 0 else None
        return str(item.data(Qt.ItemDataRole.UserRole)) if item else ""

    def _selected_offline(self) -> OfflineRecord | None:
        record_id = self._selected_offline_id()
        try:
            return self.offline_store.get(record_id) if record_id else None
        except KeyError:
            return None

    def _update_offline_actions(self) -> None:
        record = self._selected_offline()
        self.offline_open_button.setEnabled(bool(record and Path(record.local_path).is_file()))
        self.offline_upload_button.setEnabled(
            bool(record and record.status in {"local_changed", "conflict", "remote_missing"})
        )
        self.offline_download_button.setEnabled(
            bool(record and record.status in {"remote_changed", "conflict", "local_missing"})
        )
        self.offline_remove_button.setEnabled(record is not None)

    def open_offline_selected(self) -> None:
        record = self._selected_offline()
        if record and Path(record.local_path).is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(record.local_path))

    def upload_offline_selected(self) -> None:
        record = self._selected_offline()
        if not record:
            return
        if (
            not self.token
            or self.profile.device_status != "trusted"
            or record.server_url != self.profile.server_url.rstrip("/")
        ):
            QMessageBox.information(
                self,
                "Нет нужного подключения",
                "Подключитесь к серверу, которому принадлежит этот файл.",
            )
            return
        source = Path(record.local_path)
        if not source.is_file():
            return
        if record.status == "conflict":
            response = QMessageBox.question(
                self,
                "Заменить серверную версию?",
                "На сервере и компьютере есть разные изменения. Локальная версия будет "
                "загружена как новая версия файла.",
            )
            if response != QMessageBox.StandardButton.Yes:
                return
        self.transfer_store.queue_upload(
            record.server_url,
            record.space_id,
            record.logical_path,
            source,
        )
        self._refresh_transfer_cards()
        self._start_queued_transfers()
        self._show_page(self.transfers_page)

    def download_offline_selected(self) -> None:
        record = self._selected_offline()
        if not record:
            return
        if (
            not self.token
            or self.profile.device_status != "trusted"
            or record.server_url != self.profile.server_url.rstrip("/")
        ):
            QMessageBox.information(
                self,
                "Нет нужного подключения",
                "Подключитесь к серверу, которому принадлежит этот файл.",
            )
            return
        destination = Path(record.local_path)
        if record.status == "conflict" and destination.is_file():
            response = QMessageBox.question(
                self,
                "Сохранить локальную версию отдельно?",
                "Локальная версия будет переименована с пометкой conflict, затем клиент "
                "скачает серверную. Ни одна версия не потеряется.",
            )
            if response != QMessageBox.StandardButton.Yes:
                return
            backup = destination.with_name(
                f"{destination.stem}.local-conflict-{time.strftime('%Y%m%d-%H%M%S')}"
                f"{destination.suffix}"
            )
            destination.replace(backup)
        self.transfer_store.queue_download(
            record.server_url,
            record.space_id,
            record.logical_path,
            destination,
            total_bytes=record.size_bytes,
            expected_sha256=record.remote_sha256,
        )
        self._refresh_transfer_cards()
        self._start_queued_transfers()
        self._show_page(self.transfers_page)

    def remove_offline_selected(self) -> None:
        record = self._selected_offline()
        if not record:
            return
        response = QMessageBox.question(
            self,
            "Убрать из индекса?",
            "Локальный файл останется на диске, клиент лишь перестанет следить за его версиями.",
        )
        if response == QMessageBox.StandardButton.Yes:
            self.offline_store.remove(record.id)
            self._render_offline_records(self.offline_store.list())

    def _show_page(self, page: QWidget) -> None:
        self.stack.setCurrentWidget(page)
        for index, action in enumerate(self.nav_actions):
            action.setChecked(self.stack.widget(index) is page)
        if self.stack.currentIndex() < len(self.nav_actions):
            self.navigation.set_current_section(self.nav_actions[self.stack.currentIndex()].text())
        for target, button in getattr(self, "primary_navigation", {}).items():
            button.setChecked(target is page)
        if page is self.offline_page:
            self.refresh_offline_index()
        elif page is self.account_page:
            self.refresh_account()

    def _start_task(
        self,
        function: Callable[..., Any],
        success: Callable[[object], None],
        failure: Callable[[str], None],
        *arguments: Any,
        with_progress: bool = False,
        progress: Callable[[int, int], None] | None = None,
    ) -> None:
        worker = BackgroundTask(function, *arguments, with_progress=with_progress)
        self._workers.add(worker)
        worker.signals.success.connect(success)
        worker.signals.failure.connect(failure)
        if progress:
            worker.signals.progress.connect(progress)
        worker.signals.finished.connect(lambda task=worker: self._workers.discard(task))
        QThreadPool.globalInstance().start(worker)

    @staticmethod
    def _join_logical(directory: str, name: str) -> str:
        return f"{directory}/{name}" if directory else name

    def _files_error(self, title: str, message: str) -> None:
        QMessageBox.warning(self, title, message)

    def showEvent(self, event: QShowEvent) -> None:
        self._lifecycle_event(f"window_shown spontaneous={event.spontaneous()}")
        super().showEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:
        self._lifecycle_event(f"window_hidden spontaneous={event.spontaneous()}")
        super().hideEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._lifecycle_event(
            f"window_close_requested spontaneous={event.spontaneous()} "
            f"quit_requested={self._quit_requested} close_to_tray={self.profile.close_to_tray}"
        )
        if (
            not self._quit_requested
            and self.profile.close_to_tray
            and self.tray_icon is not None
            and self.tray_icon.isVisible()
        ):
            self._lifecycle_event("window_close_hidden_to_tray")
            event.ignore()
            self.hide()
            if not self._tray_notice_shown:
                self.tray_icon.showMessage(
                    "Cloud Storage продолжает работу",
                    "Передачи доступны через значок в системном трее.",
                    QSystemTrayIcon.MessageIcon.Information,
                    3500,
                )
                self._tray_notice_shown = True
            return
        self._lifecycle_event("window_close_accepted")
        self._prepare_shutdown()
        event.accept()
        # Tray support disables Qt's automatic last-window shutdown. A real
        # close must still terminate the application when hiding is disabled.
        if self.tray_icon is not None:
            self.tray_icon.hide()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _prepare_shutdown(self) -> None:
        if self._shutdown_prepared:
            return
        self._shutdown_prepared = True
        self.reconnect_timer.stop()
        self.transfer_timer.stop()
        self.drive_timer.stop()
        self.drive_manager.stop_all()
        for transfer_id in tuple(self._active_transfer_ids):
            try:
                self.transfer_store.set_status(
                    transfer_id,
                    "queued",
                    "Продолжение после перезапуска",
                )
            except KeyError:
                pass
        self.store.save(self.profile)
