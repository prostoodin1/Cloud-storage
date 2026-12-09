"""Shared, low-motion desktop shell. Network work stays outside widgets."""

from __future__ import annotations

import math
import os
import time

from PySide6.QtCore import Property, QPropertyAnimation, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap, QRadialGradient
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

LOGO = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 168 168"><path fill="#EEF2F7" fill-rule="evenodd" d="M16 91V72L40 48H66L84 30H112L138 56V70L152 84V112L130 134H38L16 112ZM36 83V104L46 114H122L132 104V93H118V65L103 50H92L75 68H48Z"/><path fill="#BDF46A" d="M84 30H112L138 56V70H118V65L103 50H64Z"/></svg>'


def motion_allowed():
    if os.environ.get("CS_REDUCE_MOTION") == "1":
        return False
    if os.name == "nt":
        try:
            import ctypes

            enabled = ctypes.c_int(1)
            ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0)
            if not enabled.value:
                return False

            class Power(ctypes.Structure):
                _fields_ = [
                    ("ac", ctypes.c_byte),
                    ("flag", ctypes.c_byte),
                    ("percent", ctypes.c_byte),
                    ("saving", ctypes.c_byte),
                    ("life", ctypes.c_ulong),
                    ("full", ctypes.c_ulong),
                ]

            power = Power()
            if (
                ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(power))
                and power.saving == 1
            ):
                return False
        except (OSError, AttributeError):
            pass
    return True


def brand_mark(size=42):
    label = QLabel()
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(LOGO).render(painter)
    painter.end()
    label.setPixmap(pixmap)
    label.setFixedSize(size, size)
    return label


class LivingSurface(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.started = time.monotonic()
        self.phase = 0.0
        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self.tick)
        self.permission_timer = QTimer(self)
        self.permission_timer.setInterval(5000)
        self.permission_timer.timeout.connect(self.update_motion)
        app = QApplication.instance()
        if app:
            app.applicationStateChanged.connect(self.update_motion)

    def update_motion(self, *_):
        active = QApplication.applicationState() == Qt.ApplicationState.ApplicationActive
        if self.isVisible() and active and motion_allowed():
            self.timer.start()
        else:
            self.timer.stop()

    def tick(self):
        self.phase = (time.monotonic() - self.started) / 22
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        self.permission_timer.start()
        self.update_motion()

    def hideEvent(self, event):
        self.timer.stop()
        self.permission_timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#0d1013"))
        for x, y, color, offset in (
            (0.12, 0.18, "#31432b", 0),
            (0.86, 0.64, "#243d39", 2),
            (0.42, 0.95, "#282d42", 4),
        ):
            gradient = QRadialGradient(
                self.width() * (x + 0.10 * math.sin(self.phase + offset)),
                self.height() * (y + 0.1 * math.cos(self.phase + offset)),
                max(self.width(), self.height()) * 0.7,
            )
            gradient.setColorAt(0, QColor(color))
            gradient.setColorAt(1, QColor(0, 0, 0, 0))
            painter.fillRect(self.rect(), gradient)


class ActionButton(QPushButton):
    def __init__(self, text, callback=None, primary=False, parent=None):
        super().__init__(text, parent)
        self.setMinimumHeight(44)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setProperty("primary", primary)
        self._hover = 0.0
        self.animation = QPropertyAnimation(self, b"hoverProgress", self)
        self.animation.setDuration(150)
        if callback:
            self.clicked.connect(callback)

    def get_hover(self):
        return self._hover

    def set_hover(self, value):
        self._hover = value
        self.update()

    hoverProgress = Property(float, get_hover, set_hover)

    def animate(self, target):
        self.animation.stop()
        if motion_allowed():
            self.animation.setStartValue(self._hover)
            self.animation.setEndValue(target)
            self.animation.start()
        else:
            self.set_hover(target)

    def enterEvent(self, event):
        self.animate(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.animate(0.0)
        super().leaveEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isEnabled() and self._hover:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(
                QColor(255, 255, 255, int((12 if self.isDown() else 22) * self._hover))
            )
            painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 10, 10)


def text(value, kind="body"):
    label = QLabel(value)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setProperty("textKind", kind)
    return label


def card(title, description=""):
    frame = QFrame()
    frame.setProperty("card", True)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(24, 22, 24, 22)
    layout.setSpacing(12)
    layout.addWidget(text(title, "section"))
    if description:
        layout.addWidget(text(description, "muted"))
    return frame, layout


class ScrollPage(QScrollArea):
    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.content = QWidget()
        self.content.setObjectName("ScrollContent")
        self.content.setStyleSheet("QWidget#ScrollContent { background: transparent; }")
        self.setWidget(self.content)


class ServerOverview(ScrollPage):
    setup_requested = Signal()
    invite_requested = Signal()
    files_requested = Signal()
    storage_requested = Signal()
    transfers_requested = Signal()

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self.content)
        layout.setContentsMargins(24, 18, 24, 24)
        layout.setSpacing(20)
        layout.addWidget(text("ВАШ СЕРВЕР", "eyebrow"))
        self.title = text("Моё облако", "hero")
        layout.addWidget(self.title)
        layout.addWidget(text("Файлы на вашем компьютере. Доступ — по приглашению.", "muted"))
        actions = QHBoxLayout()
        self.setup = ActionButton("Подключить аккаунт", self.setup_requested.emit, True)
        self.invite = ActionButton("Пригласить", self.invite_requested.emit, True)
        self.files = ActionButton("Открыть мои файлы", self.files_requested.emit)
        for button in (self.setup, self.invite, self.files):
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)
        states = QHBoxLayout()
        network, nl = card("Доступ через интернет")
        self.network = text("Проверяем подключение…")
        nl.addWidget(self.network)
        storage, sl = card("Хранилище")
        self.storage = text("Проверяем доступное место…")
        sl.addWidget(self.storage)
        sl.addWidget(ActionButton("Настроить хранилище", self.storage_requested.emit))
        states.addWidget(network)
        states.addWidget(storage)
        layout.addLayout(states)
        next_card, nl = card("Следующий шаг")
        self.next = text("Войдите в аккаунт и подключите этот сервер.")
        nl.addWidget(self.next)
        layout.addWidget(next_card)
        layout.addWidget(ActionButton("Посмотреть передачи", self.transfers_requested.emit))
        layout.addStretch()

    def update_state(self, name, health, readiness, identity):
        self.title.setText(name or "Моё облако")
        bound = bool(identity.get("enabled"))
        online = bool(health)
        self.setup.setVisible(not bound)
        self.invite.setVisible(bound)
        self.invite.setEnabled(online)
        self.files.setEnabled(bound and online)
        self.setup.setEnabled(online)
        relay = identity.get("relay") or (health or {}).get("relay") or {}
        if not online:
            network = "Сервер выключен или запускается"
        elif not bound:
            network = "Аккаунт ещё не подключён"
        elif relay.get("state") == "online":
            network = "Доступен · соединение проверено"
        elif relay.get("enabled"):
            network = "Восстанавливаем соединение"
        elif identity.get("connection", {}).get("configured"):
            network = "Настроено прежнее подключение · проверьте доступ в кабинете"
        else:
            network = "Интернет-подключение ещё не настроено"
        self.network.setText(network)
        roots = readiness.get("roots", [])
        if not online:
            state = "Проверим после запуска сервера"
        elif readiness.get("ready"):
            state = "Готово к записи"
        elif any(r.get("reason") == "storage_capacity" for r in roots):
            state = "Запись приостановлена: освободите место или выберите другой диск"
        elif roots:
            state = "Запись недоступна: проверьте папку хранения"
        else:
            state = "Выберите папку для файлов"
        self.storage.setText(state)
        self.next.setText(
            "Дождитесь запуска службы сервера."
            if not online
            else "Войдите в единый аккаунт, чтобы сервер появился у вас в кабинете."
            if not bound
            else "Настройте хранилище: пока оно не готово, загрузка файлов недоступна."
            if not readiness.get("ready")
            else "Пригласите человека: он откроет ссылку, войдёт и увидит этот сервер."
        )


class StorageHome(ScrollPage):
    advanced_requested = Signal()
    setup_requested = Signal()

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self.content)
        layout.setContentsMargins(24, 18, 24, 24)
        layout.setSpacing(20)
        layout.addWidget(text("Хранилище", "hero"))
        layout.addWidget(
            text(
                "Здесь лежат файлы участников. Лимиты защищают свободное место компьютера.", "muted"
            )
        )
        frame, body = card("Папки для файлов")
        self.roots = text("Запускаем проверку…")
        body.addWidget(self.roots)
        body.addWidget(
            ActionButton("Подключить аккаунт владельца", self.setup_requested.emit, True)
        )
        layout.addWidget(frame)
        layout.addWidget(ActionButton("Настроить папки и диски", self.advanced_requested.emit))
        layout.addStretch()

    def update_state(self, readiness):
        from cloud_storage.ui.widgets import format_bytes

        rows = []
        for root in readiness.get("roots", []):
            status = "Готово к записи" if root.get("ready") else "Запись недоступна"
            rows.append(
                f"{root.get('path', 'Папка')}\n{status} · свободно {format_bytes(root.get('free_bytes'))}"
            )
        self.roots.setText(
            "\n\n".join(rows)
            or "Папка хранения ещё не проверена. Запустите сервер и обновите данные."
        )


class LinkPage(ScrollPage):
    def __init__(self, title, description, actions):
        super().__init__()
        layout = QVBoxLayout(self.content)
        layout.setContentsMargins(24, 18, 24, 24)
        layout.setSpacing(18)
        layout.addWidget(text(title, "hero"))
        layout.addWidget(text(description, "muted"))
        for label, description, callback in actions:
            frame, body = card(label, description)
            body.addWidget(ActionButton(label, callback))
            layout.addWidget(frame)
        layout.addStretch()
