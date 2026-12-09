from __future__ import annotations

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)


def note(text: str) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def friendly_error(error) -> str:
    text = str(getattr(error, "detail", error))
    if getattr(error, "status_code", 0) == 404:
        return "Эта функция ещё недоступна на сервере. Обновите Server Core и повторите."
    if "username" in text.lower() and ("exists" in text.lower() or "unique" in text.lower()):
        return "Этот логин уже занят. Выберите другой или войдите в существующий аккаунт."
    if "password" in text.lower():
        return "Проверьте пароль: от 8 до 128 символов."
    return text[:500]


class ActionSignals(QObject):
    success = Signal(object)
    failure = Signal(object)


class Action(QRunnable):
    def __init__(self, function):
        super().__init__()
        self.function = function
        self.signals = ActionSignals()

    def run(self):
        try:
            self.signals.success.emit(self.function())
        except Exception as error:
            self.signals.failure.emit(error)


class AsyncDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.busy = False
        self.tasks = set()
        self.error = note("")
        self.error.setStyleSheet("color: #f2a4a4")
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()

    def perform(self, function, done):
        if self.busy:
            return
        self.busy = True
        self.error.clear()
        self.progress.show()
        task = Action(function)
        self.tasks.add(task)

        def finish(value, failed=False):
            self.tasks.discard(task)
            self.busy = False
            self.progress.hide()
            if failed:
                self.error.setText(friendly_error(value))
            else:
                try:
                    done(value)
                except Exception as error:
                    self.error.setText(friendly_error(error))

        task.signals.success.connect(lambda result: finish(result))
        task.signals.failure.connect(lambda error: finish(error, True))
        QThreadPool.globalInstance().start(task)

    def reject(self):
        if not self.busy:
            super().reject()

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
        else:
            super().closeEvent(event)


class AccountDialog(AsyncDialog):
    def __init__(self, client, users, parent=None):
        super().__init__(parent)
        self.client = client
        self.first_owner = not any(user.get("role") == "admin" and user.get("enabled", True) for user in users)
        self.setWindowTitle("Создать аккаунт")
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        layout.addWidget(note("Придумайте логин и пароль. С этим аккаунтом вы войдёте в клиент на компьютере и телефоне."))
        if self.first_owner:
            layout.addWidget(note("Это первый аккаунт владельца — он получит права управления сервером."))
        self.username = QLineEdit()
        self.username.setPlaceholderText("Например: ivan")
        self.username.setMaxLength(32)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setMaxLength(128)
        self.confirmation = QLineEdit()
        self.confirmation.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirmation.setMaxLength(128)
        form = QFormLayout()
        form.addRow("Логин", self.username)
        form.addRow("Пароль", self.password)
        form.addRow("Повтор пароля", self.confirmation)
        layout.addLayout(form)
        layout.addWidget(note("Логин — от 3 символов. Пароль — от 8 символов. Адрес сервера вводить не нужно."))
        layout.addWidget(self.error)
        layout.addWidget(self.progress)
        self.create = QPushButton("Создать аккаунт")
        self.create.setProperty("primary", True)
        self.create.clicked.connect(self.create_account)
        layout.addWidget(self.create)
        self.created = None

    def create_account(self):
        if self.created is not None:
            self.accept()
            return
        username, password = self.username.text().strip(), self.password.text()
        if len(username) < 3 or len(password) < 8 or password != self.confirmation.text():
            self.error.setText("Введите логин, пароль от 8 символов и совпадающий повтор пароля.")
            return

        def done(result):
            self.created = result["user"]
            self.password.clear()
            self.confirmation.clear()
            self.username.setReadOnly(True)
            self.error.setStyleSheet("color: #94d8ad")
            self.error.setText(f"Аккаунт «{self.created['username']}» создан. Пароль — тот, который вы только что выбрали.")
            self.create.setText("Готово")

        self.perform(lambda: self.client.create_user(username=username, display_name=username,
            quota_gib=100, role="admin" if self.first_owner else "member", password=password,
            prepare_access=False), done)


class ServerStartPanel(QFrame):
    setup_requested = Signal()
    account_requested = Signal()
    invite_requested = Signal()
    accounts_requested = Signal()
    devices_requested = Signal()
    portal_requested = Signal()
    identity_requested = Signal()

    def __init__(self):
        super().__init__()
        self.setProperty("card", True)
        layout = QVBoxLayout(self)
        title = note("С чего начнём?")
        title.setStyleSheet("font-size: 24px; font-weight: 700")
        layout.addWidget(title)
        identity = QPushButton('Привязать сервер к единому аккаунту')
        identity.clicked.connect(self.identity_requested)
        layout.addWidget(identity)
        layout.addWidget(note("Я владелец сервера: создаю аккаунты и приглашаю участников. На телефоне и другом ПК участник выбирает сервер и входит в свой аккаунт."))
        row = QHBoxLayout()
        for text, signal in (("Настроить сервер по шагам", self.setup_requested),
                             ("Создать аккаунт", self.account_requested),
                             ("Пригласить человека", self.invite_requested)):
            button = QPushButton(text)
            button.setMinimumHeight(44)
            button.clicked.connect(signal)
            row.addWidget(button)
        layout.addLayout(row)
        self.state = note("")
        layout.addWidget(self.state)
        accounts = QPushButton("Аккаунты и доступ →")
        accounts.clicked.connect(self.accounts_requested)
        layout.addWidget(accounts)
        self.devices = QPushButton("Новые устройства")
        self.devices.clicked.connect(self.devices_requested)
        layout.addWidget(self.devices)
        portal = QPushButton("Сайт, регистрация и лимит аккаунта")
        portal.clicked.connect(self.portal_requested)
        layout.addWidget(portal)

    def set_state(self, users, online, network, devices=()):
        pending = sum(item.get("status") == "pending" for item in devices)
        self.devices.setText(f"Подтвердить новые устройства ({pending})" if pending else "Устройства и доступ")
        enabled = sum(bool(user.get("enabled", True)) for user in users)
        self.state.setText(f"{'✓ Сервер работает' if online else 'Сервер запускается или недоступен'} · "
                           f"Аккаунтов: {enabled} · "
                           f"{'✓ Закрытая сеть настроена' if network.get('configured') else 'Следующий шаг: настроить закрытую сеть'}")


class NetworkSetupDialog(AsyncDialog):
    def __init__(self, client, users, server_name, network, internet_ready, open_network_settings, parent=None, storage_ready=None):
        super().__init__(parent)
        self.client, self.users = client, list(users)
        self.network = dict(network)
        self.internet_ready = internet_ready
        self.open_network_settings = open_network_settings
        self.setWindowTitle("Запуск сервера — шаг за шагом")
        self.setMinimumSize(600, 510)
        layout = QVBoxLayout(self)
        self.step_label = note("")
        self.step_label.setStyleSheet("font-size: 24px; font-weight: 700")
        layout.addWidget(self.step_label)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages)

        account = QWidget()
        content = QVBoxLayout(account)
        self.account_state = note("Сначала нужен аккаунт: его логин и пароль будут работать в клиенте на ПК и телефоне.")
        content.addWidget(self.account_state)
        if storage_ready is False:
            content.addWidget(note("Хранилище пока не готово к записи. На главной показана причина; подключение и создание аккаунта доступны, но перед загрузкой файлов настройте диски."))
        create = QPushButton("Создать мой аккаунт")
        create.clicked.connect(self.create_account)
        content.addWidget(create)
        self.have_account = QCheckBox("У меня уже есть аккаунт на этом сервере")
        self.have_account.setChecked(False)
        if users:
            names = ", ".join(str(user.get("username", "")) for user in users[:5])
            self.account_state.setText("На сервере уже есть аккаунты: " + names + ". Можно войти в свой или создать новый.")
        content.addWidget(self.have_account)
        content.addStretch()
        self.pages.addWidget(account)

        group = QWidget()
        content = QVBoxLayout(group)
        content.addWidget(note("Закрытая сеть показывает ваши серверы участникам из любой сети. Приглашение в неё не заменяет личный аккаунт."))
        content.addWidget(note("✓ Интернет-доступ уже работает" if internet_ready else "Сначала включите интернет-доступ сервера. Без него клиенты из других сетей не смогут подключиться."))
        if not internet_ready:
            settings = QPushButton("Открыть настройку интернет-доступа")
            settings.clicked.connect(self.configure_internet)
            content.addWidget(settings)
        self.group_name = QLineEdit(network.get("name") or "Моя сеть")
        self.server_name = QLineEdit(server_name)
        self.join_existing = QCheckBox("Добавляю сервер в существующую сеть")
        self.server_invite = QLineEdit()
        self.server_invite.setEchoMode(QLineEdit.EchoMode.Password)
        self.server_invite.setPlaceholderText("Приглашение для сервера от владельца сети")
        self.server_invite.setVisible(False)
        self.join_existing.toggled.connect(self.server_invite.setVisible)
        form = QFormLayout()
        form.addRow("Название сети", self.group_name)
        form.addRow("Название сервера", self.server_name)
        content.addLayout(form)
        content.addWidget(self.join_existing)
        content.addWidget(self.server_invite)
        content.addStretch()
        self.pages.addWidget(group)

        ready = QWidget()
        content = QVBoxLayout(ready)
        self.invitation_help = note("Для существующего аккаунта: откройте клиент → «Присоединиться к сети» → вставьте код → выберите сервер → войдите.")
        content.addWidget(self.invitation_help)
        self.code = QPlainTextEdit()
        self.code.setReadOnly(True)
        self.code.setMaximumHeight(110)
        content.addWidget(self.code)
        copy = QPushButton("Скопировать показанное приглашение")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(self.code.toPlainText()))
        content.addWidget(copy)
        show_network = QPushButton("Показать код сети для существующего аккаунта")
        show_network.clicked.connect(lambda: self.show_invitation({"code": self.network.get("client_code", "")}, "network"))
        content.addWidget(show_network)
        invite = QPushButton("Выдать приглашение с созданием нового аккаунта")
        invite.clicked.connect(self.invite_member)
        content.addWidget(invite)
        invite_server = QPushButton("Добавить ещё один сервер в эту сеть")
        invite_server.clicked.connect(self.invite_server)
        content.addWidget(invite_server)
        content.addStretch()
        self.pages.addWidget(ready)
        layout.addWidget(self.error)
        layout.addWidget(self.progress)
        row = QHBoxLayout()
        self.back = QPushButton("Назад")
        self.back.clicked.connect(lambda: self.show_step(max(0, self.pages.currentIndex() - 1)))
        self.next = QPushButton("Далее")
        self.next.setProperty("primary", True)
        self.next.clicked.connect(self.advance)
        row.addWidget(self.back)
        row.addWidget(self.next)
        layout.addLayout(row)
        self.show_step(0)

    def show_step(self, index):
        if self.busy:
            return
        self.pages.setCurrentIndex(index)
        self.step_label.setText(("1. Твой аккаунт", "2. Моя закрытая сеть", "3. Подключить клиентов")[index])
        self.back.setEnabled(index > 0)
        self.next.setText("Готово" if index == 2 else "Создать сеть и продолжить" if index == 1 and not self.network.get("configured") else "Далее")
        if index == 2:
            self.code.setPlainText(self.network.get("client_code", ""))
        self.error.clear()

    def create_account(self):
        dialog = AccountDialog(self.client, self.users, self)
        dialog.exec()
        if dialog.created:
            self.users.append(dialog.created)
            self.have_account.setChecked(True)
            self.account_state.setText(f"✓ Аккаунт «{dialog.created['username']}» создан. Запомните выбранный пароль.")

    def configure_internet(self):
        if not self.busy:
            self.reject()
            self.open_network_settings()

    def advance(self):
        if self.busy:
            return
        index = self.pages.currentIndex()
        if index == 0:
            if not self.have_account.isChecked():
                self.error.setText("Создайте аккаунт или отметьте, что он уже есть.")
                return
            self.show_step(1)
        elif index == 1:
            if self.network.get("configured"):
                self.show_step(2)
            elif not self.internet_ready:
                self.error.setText("Сначала включите интернет-доступ. Затем вернитесь к этому шагу.")
            else:
                name, server_name = self.group_name.text().strip(), self.server_name.text().strip()
                invitation = self.server_invite.text().strip() if self.join_existing.isChecked() else ""
                if not name or not server_name or (self.join_existing.isChecked() and not invitation):
                    self.error.setText("Укажите название сети, сервера и приглашение, если присоединяетесь к готовой сети.")
                    return
                self.perform(lambda: self.client.setup_private_network(name, server_name, invitation), self.network_created)
        else:
            self.accept()

    def network_created(self, network):
        self.network = network
        self.show_step(2)

    def invite_member(self):
        self.perform(lambda: self.client.create_member_invitation(),
                     lambda result: self.show_invitation(result, "member"))

    def invite_server(self):
        self.perform(self.client.create_server_network_invitation,
                     lambda result: self.show_invitation(result, "server"))

    def show_invitation(self, result, kind):
        self.code.setPlainText(result['code'])
        self.invitation_help.setText({
            'network': 'Для существующего аккаунта: клиент → «Присоединиться к сети» → код → сервер → вход.',
            'member': 'Для нового участника: клиент → «Присоединиться к сети» → приглашение → «Создать аккаунт». Приглашение одноразовое.',
            'server': 'Для другого сервера: Server Manager → «Настроить сервер» → «Добавляю сервер в существующую сеть». Это не приглашение для обычного клиента.',
        }[kind])


class DevicesDialog(AsyncDialog):
    def __init__(self, client, devices, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Подтвердить устройства')
        self.setMinimumWidth(530)
        layout = QVBoxLayout(self)
        layout.addWidget(note('Разрешайте только свои устройства или знакомых участников. Сверьте имя устройства с человеком, который сейчас входит.'))
        pending = [item for item in devices if item.get('status') == 'pending']
        if not pending:
            layout.addWidget(note('Новых запросов нет. При входе с нового устройства запрос появится здесь.'))
        for item in pending:
            row = QHBoxLayout()
            row.addWidget(note(f"{item.get('username', '')} · {item.get('name', '')} · {item.get('platform', '')}"))
            button = QPushButton('Разрешить')
            def approve(_checked=False, identifier=item['id'], control=button):
                self.perform(lambda: client.approve_device(identifier), lambda _: self.approved(control))
            button.clicked.connect(approve)
            row.addWidget(button)
            layout.addLayout(row)
        layout.addWidget(self.error)
        layout.addWidget(self.progress)
        close = QPushButton('Готово')
        close.clicked.connect(self.reject)
        layout.addWidget(close)

    def approved(self, button):
        button.setText('✓ Разрешено')
        button.setEnabled(False)


class PortalSettingsDialog(AsyncDialog):
    def __init__(self, client, origin, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Сайт Cloud Storage и регистрация')
        self.client = client
        layout = QVBoxLayout(self)
        layout.addWidget(note('На сайте участник выбирает сервер, регистрируется и входит. Эти же логин и пароль работают в приложении и для диска в Проводнике.'))
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        open_site = QPushButton('Открыть сайт Cloud Storage')
        open_site.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(origin)))
        layout.addWidget(open_site)
        state = client.portal_settings()
        self.registration = QCheckBox('Разрешить регистрацию новых участников')
        self.registration.setChecked(state['registration_enabled'])
        self.listing = QCheckBox('Показывать этот сервер в общем каталоге')
        self.listing.setChecked(state.get('public_listing', False))
        self.quota = QSpinBox()
        self.quota.setRange(1, 10240)
        self.quota.setSuffix(' ГБ')
        self.quota.setValue(state['quota_gib'])
        layout.addWidget(self.registration)
        layout.addWidget(self.listing)
        form = QFormLayout()
        form.addRow('Лимит нового аккаунта', self.quota)
        layout.addLayout(form)
        layout.addWidget(note('Публикация показывает имя и адрес сервера всем. Закрытая сеть сохраняет отдельные приглашения. Квота не резервирует физическое место: перед загрузкой должны быть готовы диски.'))
        layout.addWidget(self.error)
        layout.addWidget(self.progress)
        save = QPushButton('Сохранить настройки')
        save.clicked.connect(lambda: self.perform(lambda: client.update_portal_settings(
            self.registration.isChecked(), self.listing.isChecked(), self.quota.value()), lambda _: self.accept()))
        layout.addWidget(save)
