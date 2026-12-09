from __future__ import annotations

import ctypes
import os
import socket
from pathlib import Path
from urllib.parse import quote

from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from cloud_storage.ui.widgets import make_header


class NetworkSharePage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.addWidget(make_header("Сетевой диск", "Папки Windows для устройств в локальной сети."))
        instructions = QLabel(
            "Выберите отдельную папку для файлов и выдайте доступ конкретной учётной записи "
            "Windows. Системные папки и каталоги данных Cloud Storage оставьте закрытыми."
        )
        instructions.setWordWrap(True)
        layout.addWidget(instructions)

        self.create = QPushButton("Открыть мастер общего доступа Windows")
        self.create.setProperty("primary", True)
        self.create.clicked.connect(self._open_wizard)
        self.refresh = QPushButton("Обновить список папок")
        self.refresh.clicked.connect(self._refresh_shares)
        actions = QHBoxLayout()
        actions.addWidget(self.create)
        actions.addWidget(self.refresh)
        actions.addStretch()
        layout.addLayout(actions)

        self.host = QLineEdit(socket.gethostname())
        self.host.textChanged.connect(self._update_addresses)
        self.share = QComboBox()
        self.share.currentTextChanged.connect(self._update_addresses)
        self.windows_address = QLineEdit()
        self.smb_address = QLineEdit()
        form = QFormLayout()
        form.addRow("Имя сервера или IPv4", self.host)
        form.addRow("Общая папка", self.share)
        for label, field in (
            ("Проводник Windows", self.windows_address),
            ("Адрес SMB", self.smb_address),
        ):
            field.setReadOnly(True)
            row = QHBoxLayout()
            row.addWidget(field, 1)
            copy = QPushButton("Копировать")
            copy.clicked.connect(
                lambda _checked=False, value=field: QApplication.clipboard().setText(value.text())
            )
            row.addWidget(copy)
            form.addRow(label, row)
        layout.addLayout(form)
        hint = QLabel(
            "На Android подключите этот адрес в файловом приложении с поддержкой SMB. "
            "Для выбора в Blackmagic Camera «Media → Save Clips to → Files» нужна папка, "
            "доступная в системном выборе файлов Android. Перед съёмкой проверьте, "
            "что папка открывается и тестовый клип записывается и воспроизводится."
        )
        hint.setWordWrap(True)
        hint.setProperty("muted", True)
        layout.addWidget(hint)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        layout.addStretch()
        if os.name != "nt":
            self.create.setEnabled(False)
            self.refresh.setEnabled(False)
            self.status.setText("Настройка общих папок доступна в Windows.")

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if os.name == "nt":
            self._refresh_shares()

    def _open_wizard(self) -> None:
        wizard = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "shrpubw.exe"
        shell_execute = ctypes.windll.shell32.ShellExecuteW
        shell_execute.restype = ctypes.c_ssize_t
        result = shell_execute(None, "runas", str(wizard), None, None, 1)
        if result <= 32:
            self.status.setText("Не удалось открыть мастер общего доступа. Проверьте права Windows.")
        else:
            self.status.setText("После настройки папки вернитесь сюда и обновите список.")

    def _refresh_shares(self) -> None:
        import pywintypes
        import win32net

        previous = self.share.currentText()
        names = []
        resume = 0
        try:
            while True:
                shares, _total, resume = win32net.NetShareEnum(None, 1, resume)
                names.extend(
                    item["netname"] for item in shares
                    if item["type"] == 0 and not item["netname"].endswith("$")
                )
                if not resume:
                    break
        except pywintypes.error:
            self.status.setText("Не удалось прочитать список общих папок Windows.")
            return
        self.share.clear()
        self.share.addItems(sorted(set(names), key=str.casefold))
        if previous in names:
            self.share.setCurrentText(previous)
        self.status.setText("" if names else "Общих папок пока нет. Создайте папку через мастер Windows.")

    def _update_addresses(self) -> None:
        host, share = self.host.text().strip(), self.share.currentText()
        if not host or not share or not all(char.isalnum() or char in ".-" for char in host):
            self.windows_address.clear()
            self.smb_address.clear()
            return
        self.windows_address.setText(f"\\\\{host}\\{share}")
        self.smb_address.setText(f"smb://{host}/{quote(share, safe='')}")
