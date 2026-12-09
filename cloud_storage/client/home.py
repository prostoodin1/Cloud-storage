from PySide6.QtCore import Signal
from PySide6.QtGui import QColor, QPainter, QRadialGradient
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from cloud_storage.ui.experience import ActionButton


class Aurora(QWidget):
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#0b111c"))
        for x, y, color in ((0.1, 0.2, "#395d8b"), (0.85, 0.3, "#735772"), (0.5, 0.95, "#236b6c")):
            gradient = QRadialGradient(self.width() * x, self.height() * y, self.width() * 0.6)
            gradient.setColorAt(0, QColor(color))
            gradient.setColorAt(1, QColor(0, 0, 0, 0))
            painter.fillRect(self.rect(), gradient)


class HomePage(QWidget):
    server_selected = Signal(object)
    profile_selected = Signal(str)
    website_requested = Signal()
    account_requested = Signal()
    files_requested = Signal()
    refresh_requested = Signal()
    invitation_requested = Signal()
    drive_requested = Signal()
    identity_requested = Signal()

    def __init__(self):
        super().__init__()
        self.rows = []
        self.profile_rows = []
        outer = QVBoxLayout(self)
        outer.setContentsMargins(38, 28, 38, 28)
        outer.addStretch()
        eyebrow = QLabel("ВАШЕ ЛИЧНОЕ ОБЛАКО")
        eyebrow.setStyleSheet("color: #b6c8dc; font-size: 11px; letter-spacing: 3px")
        outer.addWidget(eyebrow)
        title = QLabel("Всё своё. В одном месте.")
        title.setStyleSheet("font-size: 32px; font-weight: 700; color: white")
        outer.addWidget(title)
        subtitle = QLabel(
            "Один аккаунт Cloud Storage. Войдите, чтобы открыть свои серверы и файлы."
        )
        subtitle.setWordWrap(True)
        outer.addWidget(subtitle)
        identity = ActionButton("Войти", primary=True)
        self.identity_button = identity
        identity.setProperty("primary", True)
        identity.clicked.connect(self.identity_requested)
        outer.addWidget(identity)
        panel = QFrame()
        panel.setStyleSheet(
            "QFrame {background: rgba(15, 23, 35, 205); border: 1px solid #536274; border-radius: 20px;} QListWidget {background: transparent; border: 0;} QListWidget::item {padding: 14px 12px; margin: 4px 0; border: 1px solid transparent; border-radius: 12px;} QListWidget::item:selected {background: rgba(215,190,145,35); border-color: #9c8b73; color: #fff;} QLabel {background: transparent; border: 0;}"
        )
        columns = QHBoxLayout(panel)
        columns.setContentsMargins(24, 24, 24, 24)
        left, right = QVBoxLayout(), QVBoxLayout()
        left.addWidget(QLabel("МОИ АККАУНТЫ"))
        self.profiles = QListWidget()
        self.profiles.setMinimumHeight(155)
        self.profiles.setMaximumHeight(220)
        self.profiles.itemDoubleClicked.connect(lambda _: self.open_profile())
        left.addWidget(self.profiles)
        saved = QPushButton("Открыть выбранный аккаунт")
        saved.clicked.connect(self.open_profile)
        left.addWidget(saved)
        self.account = QLabel("Войдите, чтобы увидеть свои файлы и лимит.")
        self.account.setWordWrap(True)
        left.addWidget(self.account)
        for label, signal in [
            ("Личный кабинет", self.account_requested),
            ("Мои файлы", self.files_requested),
            ("Подключить диск к Проводнику", self.drive_requested),
        ]:
            button = QPushButton(label)
            button.clicked.connect(signal)
            left.addWidget(button)
        right.addWidget(QLabel("ДОСТУПНЫЕ СЕРВЕРЫ"))
        self.servers = QListWidget()
        self.servers.setMinimumHeight(155)
        self.servers.setMaximumHeight(220)
        self.servers.itemDoubleClicked.connect(lambda _: self.open_server())
        right.addWidget(self.servers)
        connect = QPushButton("Выбрать сервер и войти")
        connect.setProperty("primary", True)
        connect.clicked.connect(self.open_server)
        right.addWidget(connect)
        signup = QPushButton("Создать единый аккаунт на сайте")
        signup.clicked.connect(self.website_requested)
        right.addWidget(signup)
        invitation = QPushButton("У меня приглашение в закрытую сеть")
        invitation.clicked.connect(self.invitation_requested)
        right.addWidget(invitation)
        refresh = QPushButton("Обновить список")
        refresh.clicked.connect(self.refresh_requested)
        right.addWidget(refresh)
        self.status = QLabel("Вход выполняется в браузере. Пароль остаётся на сайте.")
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        self.catalog_status = QLabel("Проверяем прежние подключения…")
        self.catalog_status.setWordWrap(True)
        right.addWidget(self.catalog_status)
        columns.addLayout(left, 1)
        columns.addLayout(right, 1)
        panel.setVisible(False)
        legacy = QPushButton("Сохранённые подключения и прежний вход")
        legacy.clicked.connect(lambda: panel.setVisible(not panel.isVisible()))
        outer.addWidget(legacy)
        outer.addWidget(panel)
        outer.addStretch()

    def resizeEvent(self, event):
        super().resizeEvent(event)

    def set_servers(self, rows):
        self.rows = rows
        self.servers.clear()
        for row in rows:
            self.servers.addItem(
                row["name"]
                + "\n"
                + (
                    f"{row.get('quota_gib', 100)} ГБ на новый аккаунт · в сети"
                    if row["online"]
                    else "Сервер недоступен"
                )
            )
        if rows:
            self.servers.setCurrentRow(0)
        self.catalog_status.setText(
            (
                "Хранилище сервера пока не готово к записи. Вход доступен; владельцу нужно настроить диски."
                if any(row.get("storage_ready") is False for row in rows)
                else "Выберите сервер для прежнего входа."
            )
            if rows
            else "Серверов пока нет. Обновите список или откройте приглашение."
        )

    def set_profiles(self, profiles):
        profiles = [item for item in profiles if item.username or item.device_id]
        self.profile_rows = profiles
        self.profiles.clear()
        for item in profiles:
            self.profiles.addItem(f"{item.server_name} · {item.username or 'вход не выполнен'}")
        if profiles:
            self.profiles.setCurrentRow(0)
        else:
            self.profiles.addItem("Пока нет аккаунтов.\nВыберите сервер справа, чтобы начать.")

    def open_server(self):
        index = self.servers.currentRow()
        if index >= 0 and self.rows[index]["online"]:
            self.server_selected.emit(self.rows[index])

    def open_profile(self):
        index = self.profiles.currentRow()
        if 0 <= index < len(self.profile_rows):
            self.profile_selected.emit(self.profile_rows[index].profile_id)
