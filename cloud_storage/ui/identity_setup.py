"""Owner workflow. Writes through the authenticated local Manager API only."""

from __future__ import annotations

import uuid

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFileDialog,
    QFormLayout,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from cloud_storage.client.identity import IDENTITY_ORIGIN, IdentityClient
from cloud_storage.client.settings import default_client_data_directory
from cloud_storage.ui.onboarding import AsyncDialog, note


class IdentitySetupDialog(AsyncDialog):
    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Мой сервер Cloud Storage")
        self.resize(620, 560)
        self.client = client
        self.authority = IdentityClient(default_client_data_directory())
        self.owner = None
        layout = QVBoxLayout(self)
        layout.addWidget(
            note(
                "1. Войдите в единый аккаунт.\n2. Назовите сервер и выберите папку.\n3. Подтвердите привязку."
            )
        )
        login = QPushButton("Войти через браузер")
        login.clicked.connect(self.login)
        layout.addWidget(login)
        security = QPushButton("Настроить двухфакторную защиту на сайте")
        security.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(IDENTITY_ORIGIN + "/account/"))
        )
        layout.addWidget(security)
        self.name = QLineEdit(client.config.server_name)
        self.folder = QLineEdit()
        self.folder.setReadOnly(True)
        pick = QPushButton("Выбрать папку хранения")
        pick.clicked.connect(self.pick_folder)
        layout.addWidget(pick)
        self.quota = QSpinBox()
        self.quota.setRange(1, 10240)
        self.quota.setValue(10)
        self.quota.setSuffix(" ГиБ")
        form = QFormLayout()
        form.addRow("Название сервера", self.name)
        form.addRow("Папка", self.folder)
        form.addRow("Лимит владельца", self.quota)
        layout.addLayout(form)
        layout.addWidget(
            note(
                "Защита свободного места диска сохраняется. Квота не резервирует физическое место.\nЗакрытый тест: подключение Cloudflare для этого сервера должно быть подготовлено организатором."
            )
        )
        self.finish = QPushButton("Проверить и привязать сервер")
        self.finish.setEnabled(False)
        self.finish.clicked.connect(self.bind)
        layout.addWidget(self.finish)
        layout.addWidget(self.error)
        layout.addWidget(self.progress)
        def loaded_roots(rows):
            if rows and not self.folder.text():
                self.folder.setText(rows[0]['path'])
        self.perform(self.client.list_storage_roots, loaded_roots)

    def pick_folder(self):
        value = QFileDialog.getExistingDirectory(self, "Папка для файлов Cloud Storage")
        if value:
            self.folder.setText(value)

    def login(self):
        def action():
            if self.authority.vault.load():
                try:
                    return self.authority.request("/v2/me")
                except (ValueError, OSError):
                    pass
            self.authority.login()
            return self.authority.request("/v2/me")

        def done(owner):
            self.owner = owner
            self.finish.setEnabled(bool(owner["mfa"]))
            self.error.setText(
                "Вы вошли: "
                + owner["email"]
                + (
                    ""
                    if owner["mfa"]
                    else "\nВключите двухфакторную защиту на сайте, затем повторите вход."
                )
            )

        self.perform(action, done)

    def bind(self):
        if (
            not self.owner
            or not self.owner["mfa"]
            or not self.name.text().strip()
            or not self.folder.text()
        ):
            self.error.setText("Войдите, включите защиту и выберите папку.")
            return
        name, folder, quota = self.name.text().strip(), self.folder.text(), self.quota.value()

        def action():
            roots = self.client.list_storage_roots()
            current = next(
                (
                    row
                    for row in roots
                    if row["path"].replace("\\", "/").rstrip("/").casefold()
                    == folder.replace("\\", "/").rstrip("/").casefold()
                ),
                None,
            )
            if current is None:
                prepared = [
                    {
                        key: row[key]
                        for key in [
                            "disk_id",
                            "path",
                            "priority",
                            "max_fill_percent",
                            "write_enabled",
                            "purpose",
                        ]
                        if key in row
                    }
                    | {
                        "min_free_gib": max(
                            0, int(row.get("min_free_bytes", 10 * 1024**3) // 1024**3)
                        )
                    }
                    for row in roots
                ]
                prepared.append(
                    {
                        "disk_id": "identity-" + uuid.uuid4().hex,
                        "path": folder,
                        "priority": 50,
                        "max_fill_percent": 90,
                        "min_free_gib": 10,
                        "write_enabled": True,
                        "purpose": "primary",
                    }
                )
                roots = self.client.sync_storage_roots(prepared)
                current = next(
                    row
                    for row in roots
                    if row["path"].replace("\\", "/").rstrip("/").casefold()
                    == folder.replace("\\", "/").rstrip("/").casefold()
                )
            readiness = self.client.storage_readiness()
            selected_ready = any(row['id']==current['id'] and row['ready'] for row in readiness.get('roots',[]))
            ownership = self.client._manager_request(
                "/v1/admin/identity/ownership",
                method="POST",
                payload={"account_id": self.owner["id"]},
            )
            grant = self.authority.request(
                "/v2/servers", {"name": name, "quota_gib": quota, **ownership}
            )
            grant["storage_root_id"] = current["id"]
            self.client._manager_request("/v1/admin/identity", method="POST", payload=grant)
            self.client.update_portal_settings(False, False, quota)
            return {'id':grant['id'],'ready':selected_ready}

        def done(server):
            self.finish.setEnabled(False)
            self.error.setText(
                "Сервер привязан. Он появится в «Моих серверах» после проверки соединения. Приглашения создаются на сайте, в управлении этим сервером."
                + ('' if server['ready'] else '\nЗапись пока недоступна: проверьте свободное место и настройки диска. Вход и чтение существующих файлов доступны. Защитные лимиты не изменены.')
            )

        self.perform(action, done)
