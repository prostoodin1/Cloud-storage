import asyncio
import socket

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import (
    Button,
    Checkbox,
    Collapsible,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    LoadingIndicator,
    Log,
    Select,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
)

from . import __version__
from .manager import ServerController, create_profile
from .profile import available_disks, path_from
from .update_ui import UpdateScreen
from .updates import UpdateClient, UpdateError


def attention_reasons(value):
    """Actionable current conditions; ordinary stopped/offline states are not errors."""
    reasons = {}
    if value.get("state") == "unmanaged":
        reasons["home"] = "Порт сервера занят другим процессом"
    volumes = value.get("volumes", [])
    if any(not item["online"] for item in volumes):
        reasons["storage"] = "Папка хранения недоступна — проверьте подключение диска"
    elif any(item["total"] and item["free"] / item["total"] < 0.05 for item in volumes):
        reasons["storage"] = "На диске хранения осталось менее 5% свободного места"
    if (
        value.get("signup")
        and value.get("mail_configured") is False
        and value.get("network_account", {}).get("status") != "linked"
    ):
        reasons["access"] = "Регистрация открыта, но отправка писем не настроена"
    pending = sum(
        1
        for user in value.get("users", [])
        if user.get("verified") and user.get("enabled") and not user.get("approved", 1)
    )
    if pending:
        reasons["access"] = f"Ожидают разрешения на вход: {pending}"
    tunnel = value.get("public_tunnel") or {}
    if tunnel.get("status") in {"error", "failed", "disconnected"}:
        reasons["zrok"] = tunnel.get("detail") or "Публичное подключение прервано"
    return reasons


def human_size(value):
    value = float(value)
    for unit in ("Б", "КиБ", "МиБ", "ГиБ", "ТиБ"):
        if value < 1024 or unit == "ТиБ":
            return f"{value:.1f} {unit}"
        value /= 1024


def free_port():
    for port in range(8800, 8910, 10):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                pass
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Confirm(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Отмена")]

    def action_cancel(self):
        self.dismiss(False)

    def __init__(self, message):
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="confirm-box"):
            yield Label(self.message, markup=False)
            with Horizontal(classes="actions"):
                yield Button("Подтвердить", id="yes", variant="warning")
                yield Button("Отмена", id="no")

    def on_button_pressed(self, event):
        self.dismiss(event.button.id == "yes")


class Setup(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Отмена")]

    def action_cancel(self):
        self.dismiss(False)

    def __init__(self, config, mail=None):
        super().__init__()
        self.config, self.mail, self.port = config, mail, free_port()

    def compose(self) -> ComposeResult:
        with Vertical(id="setup-box"):
            with VerticalScroll(id="setup-fields"):
                yield from self.fields()
            with Horizontal(classes="actions"):
                yield Button("Создать сервер", id="setup-save", variant="primary")
                yield Button("Отмена", id="setup-cancel")

    def fields(self):
        yield Label("Настройка своего сервера", classes="title")
        yield Static(
            "Выберите отдельные папки. Форматирование дисков не выполняется.", markup=False
        )
        yield Static("Определяю доступные диски…", id="available-disks", markup=False)
        yield Label("Название")
        yield Input("Cloud Storage", id="setup-name")
        yield Label("Папка аккаунтов и настроек")
        yield Input(str(self.config.parent / "server-state"), id="setup-state")
        yield Label("Папки файлов — каждая с новой строки")
        yield TextArea(str(self.config.parent / "files"), id="setup-roots")
        yield Label("Локальный порт")
        yield Input(str(self.port), id="setup-port", type="integer")
        yield Label("Адрес сайта — для начала можно локальный")
        yield Input(f"http://127.0.0.1:{self.port}", id="setup-url")
        yield Label("Приватный файл почты (или SMTP_* из окружения)")
        yield Input(str(self.mail) if self.mail else "", id="setup-mail")
        yield Static("Публичный адрес требует отдельной настройки сети и HTTPS.", markup=False)
        yield Static("", id="setup-error", markup=False)

    async def on_mount(self):
        disks = await asyncio.to_thread(available_disks)
        self.query_one("#available-disks", Static).update(
            "Диски: " + "; ".join(f"{root} свободно {human_size(free)}" for root, free, _ in disks)
        )

    async def on_button_pressed(self, event):
        if event.button.id == "setup-cancel":
            self.dismiss(False)
            return
        if event.button.id != "setup-save":
            return
        event.button.disabled = True
        try:
            name = self.query_one("#setup-name", Input).value
            state = path_from(self.query_one("#setup-state", Input).value, self.config.parent)
            roots = [
                path_from(line.strip().strip('"'), self.config.parent)
                for line in self.query_one("#setup-roots", TextArea).text.splitlines()
                if line.strip()
            ]
            port = int(self.query_one("#setup-port", Input).value)
            origin = self.query_one("#setup-url", Input).value.strip()
            raw_mail = self.query_one("#setup-mail", Input).value.strip().strip('"')
            mail = path_from(raw_mail, self.config.parent) if raw_mail else None
            await asyncio.to_thread(
                create_profile, self.config, name, state, roots, port, origin, mail
            )
            self.dismiss(True)
        except Exception as error:
            self.query_one("#setup-error", Static).update(str(error))
            event.button.disabled = False


class ServerPanel(App):
    ENABLE_COMMAND_PALETTE = False
    TITLE = "Cloud Storage · панель сервера"
    SUB_TITLE = __version__
    BINDINGS = [
        ("1", 'tab("home")', "Главная"),
        ("2", 'tab("storage")', "Хранилище"),
        ("3", 'tab("access")', "Доступ"),
        ("4", 'tab("journal")', "Журнал"),
        ("5", 'tab("zrok")', "zrok2"),
        ("r", "refresh", "Обновить"),
        ("q", "quit", "Закрыть панель"),
    ]
    CSS = """
    Screen { background: #000000; color: #edf5e6; }
    Header { background: #000000; }
    Footer { background: #000000; }
    TabbedContent { height: 1fr; }
    TabPane { padding: 1 2; }
    .title { color: #bdf05b; text-style: bold; margin-bottom: 1; }
    .actions { height: 3; margin: 1 0; }
    .actions Button { margin-right: 1; min-width: 16; }
    Static { height: auto; margin-bottom: 1; }
    Input { margin-bottom: 1; }
    #notice { color: #c4f277; height: auto; padding: 0 2; }
    #state { text-style: bold; color: #c4f277; }
    #activity { height: 1; margin: 0 2; color: #bdf05b; display: none; }
    #attention { color: #ff6b6b; padding: 0 2; display: none; }
    Button { border: round #52683b; background: #10160b; }
    Button:hover { background: #25351a; border: round #bdf05b; }
    Button:focus { text-style: bold; border: round #bdf05b; }
    Button.-active { background: #bdf05b; color: #000000; }
    Tab.-active { color: #bdf05b; text-style: bold; }
    #transfers { height: 10; }
    #volumes { height: 10; }
    #users { height: 10; }
    #events { height: 1fr; }
    Confirm, Setup { align: center middle; background: #000000aa; }
    #confirm-box { width: 76; height: auto; max-height: 80%; padding: 2; background: #000000; border: round #bcf065; }
    #setup-box { width: 90; max-width: 95%; height: 95%; padding: 1 2; background: #000000; border: round #bcf065; }
    #setup-roots { height: 5; margin-bottom: 1; }
    #setup-fields { height: 1fr; }
    #setup-error { color: #ffb4a9; }
    """

    def __init__(
        self, config, default_mail=None, controller=None, initial_tab="home", update_client=None
    ):
        super().__init__()
        self.register_theme(
            Theme(
                name="cloud-storage",
                primary="#bdf05b",
                secondary="#789d5f",
                background="#000000",
                surface="#000000",
                panel="#000000",
                foreground="#edf5e6",
                dark=True,
            )
        )
        self.controller = controller or ServerController(config)
        self.default_mail = default_mail
        self.initial_tab = initial_tab
        self.snapshot_value = {"state": "unconfigured", "users": [], "transfers": []}
        self.busy = False
        self.checking_network = False
        self.refreshing = False
        self.users_revision = None
        self.users_rows = []
        self.access_revision = None
        self.last_log = None
        self.mesh_revision = None
        self.zrok_revision = None
        self.action_error = None
        self.read_error = None
        self.update_client = update_client
        self.update_release = None
        self.checking_updates = False
        self.update_recovery_failed = False

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield LoadingIndicator(id="activity")
        yield Static("", id="notice", markup=False)
        yield Static("", id="attention", markup=False)
        with TabbedContent(initial=self.initial_tab, id="tabs"):
            with TabPane("Главная", id="home"):
                with VerticalScroll():
                    yield Static("Состояние сервера", classes="title")
                    yield Static("Читаю состояние…", id="state", markup=False)
                    yield Static("Проверяю обновления…", id="update-status", markup=False)
                    yield Button("Проверить обновления", id="check-updates")
                    yield Static("", id="summary", markup=False)
                    yield Static("", id="home-network", markup=False)
                    yield Static("", id="home-mesh", markup=False)
                    with Horizontal(classes="actions"):
                        yield Button("Настроить", id="setup")
                        yield Button("Запустить", id="start", variant="primary")
                        yield Button("Публично", id="publish")
                        yield Button("Остановить", id="stop", variant="warning")
                    yield Static(
                        "Закрытие этой панели не останавливает фоновый сервер.", markup=False
                    )
                    yield Label("Текущие загрузки")
                    yield DataTable(id="transfers", cursor_type="row")
            with TabPane("Хранилище", id="storage"):
                with VerticalScroll():
                    yield Static("Диски и папки файлов", classes="title")
                    yield Static(
                        "Изменения списка дисков выполняются на остановленном сервере. Уже записанные файлы не перемещаются.",
                        markup=False,
                    )
                    yield DataTable(id="volumes", cursor_type="row")
                    yield Input(
                        placeholder="Новая папка, например D:\\CloudStorage", id="new-volume"
                    )
                    with Horizontal(classes="actions"):
                        yield Button("Добавить папку", id="add-volume")
                        yield Button("Убрать выбранную", id="remove-volume")
            with TabPane("zrok2", id="zrok"):
                with VerticalScroll():
                    yield Static("Подключение Cloud Storage", classes="title")
                    yield Static("", id="network-account", markup=False)
                    with Horizontal(classes="actions"):
                        yield Button("Привязать сервер", id="network-pair", variant="primary")
                        yield Button("Проверить привязку", id="network-finish")
                    with Collapsible(
                        title="Свой zrok / ручные настройки", collapsed=True, id="zrok-advanced"
                    ):
                        yield Input(
                            id="network-service",
                            placeholder="Файл настроек общей сети — для оператора стенда",
                        )
                        yield Static(
                            "Публичный адрес через zrok2 — дополнительные настройки",
                            classes="title",
                        )
                        yield Static(
                            "1. Установите zrok2. 2. Подключите аккаунт. 3. Сохраните имя и закрепите адрес. После этого обычная кнопка «Запустить» поднимет туннель автоматически.",
                            markup=False,
                        )
                        yield Static("", id="zrok-status", markup=False)
                        with Horizontal(classes="actions"):
                            yield Button("Установить zrok2", id="zrok-install")
                            yield Button("Аккаунт zrok", id="zrok-account")
                        yield Label(
                            "Токен аккаунта — только для первого подключения; не отправляйте его в чат"
                        )
                        yield Input(
                            password=True,
                            id="zrok-token",
                            placeholder="Если аккаунт уже подключён, оставьте пустым",
                        )
                        yield Button("Подключить аккаунт", id="zrok-enable")
                        yield Label("API zrok2 (готовое значение для облачного сервиса)")
                        yield Input(value="https://api-v2.zrok.io", id="zrok-api")
                        yield Label("Пространство имён")
                        yield Input(value="public", id="zrok-namespace")
                        yield Label("Имя постоянного адреса — латинские буквы, цифры и дефис")
                        yield Input(id="zrok-name")
                        yield Checkbox(
                            "Поднимать zrok2 вместе с сервером", value=True, id="zrok-auto"
                        )
                        with Horizontal(classes="actions"):
                            yield Button("Сохранить", id="zrok-save", variant="primary")
                            yield Button("Закрепить имя", id="zrok-reserve")
                            yield Button("Запустить с zrok2", id="zrok-start")
                        yield Static(
                            "У myzrok.io бесплатный тариф — 5 ГБ/сутки. Для своего API ограничения задаёт его владелец, тариф myzrok.io не используется. HTTPS завершается на выбранном шлюзе. Настройки меняются при остановленном сервере.",
                            markup=False,
                        )
            with TabPane("Доступ", id="access"):
                with VerticalScroll():
                    yield Static("Интернет и пользователи", classes="title")
                    yield Static("", id="network-detail", markup=False)
                    yield Button("Проверить сеть", id="diagnose")
                    yield Label("Адрес сайта (DNS и HTTPS настраиваются отдельно)")
                    yield Input(id="public-url")
                    yield Label("Локальный порт сервера")
                    yield Input(id="listen-port", type="integer")
                    yield Label("Приватный файл почты — пусто для SMTP_* из окружения")
                    yield Input(id="mail-config")
                    yield Select(
                        [("Сервер: открытый", "open"), ("Сервер: закрытый", "closed")],
                        value="open",
                        allow_blank=False,
                        id="access-mode",
                    )
                    yield Static(
                        "Открытый — вход после подтверждения почты. Закрытый — после одобрения владельца.",
                        markup=False,
                    )
                    yield Checkbox("Принимать новые регистрации и запросы", id="signup")
                    yield Label("Лимит одного аккаунта в ГиБ — пусто без отдельной квоты")
                    yield Input(id="quota", type="integer")
                    yield Button("Сохранить настройки", id="save-access")
                    yield Static(
                        "Настройки меняются на остановленном сервере. Доступ пользователя можно менять во время работы.",
                        markup=False,
                    )
                    yield DataTable(id="users", cursor_type="row")
                    yield Static(
                        "Показаны первые 200 пользователей. Сеансы — аккаунты с действующим входом, не число открытых вкладок.",
                        markup=False,
                    )
                    yield Button("Изменить доступ выбранного", id="user-access")
                    yield Static("Помощь общей сети (экспериментально)", classes="title")
                    yield Checkbox(
                        "Помогать передавать зашифрованные данные", id="mesh-help", value=True
                    )
                    yield Label("Общая скорость ретрансляции в МиБ/с")
                    yield Input(value="2", id="mesh-rate", type="integer")
                    yield Label("Дневной трафик ретрансляции в ГиБ; 0 — не передавать")
                    yield Input(value="1", id="mesh-daily", type="integer")
                    yield Button("Сохранить помощь сети", id="save-mesh")
            with TabPane("Журнал", id="journal"):
                yield Static("Последние события и сообщения сервера", classes="title")
                yield Log(id="events", auto_scroll=True, max_lines=250)
        yield Footer()

    async def on_mount(self):
        self.theme = "cloud-storage"
        self.query_one("#transfers", DataTable).add_columns("Файл", "Принято", "Размер", "Готово")
        self.query_one("#volumes", DataTable).add_columns("Папка", "Состояние", "Свободно", "Всего")
        self.query_one("#users", DataTable).add_columns("Email", "Почта", "Доступ")
        try:
            from .deployment import installation_root, read_pointer
            from .update_install import UpdateInstaller

            root = installation_root()
            if root:
                await asyncio.to_thread(UpdateInstaller(self.controller, root, None).recover)
                if read_pointer(root) != __version__:
                    self.exit(result="restart")
                    return
        except UpdateError as error:
            self.update_recovery_failed = True
            self.action_error = str(error)
            self.message("Обновление требует внимания: " + str(error))
        await self.refresh_status()
        self.set_interval(2, self.refresh_status)
        if not self.update_recovery_failed:
            self.run_worker(self.check_updates(), group="update-check", exclusive=True)

    async def check_updates(self):
        if self.checking_updates:
            return
        self.checking_updates = True
        button = self.query_one("#check-updates", Button)
        button.disabled = True
        self.update_activity()
        status = self.query_one("#update-status", Static)
        status.update("Проверяю обновления…")
        try:
            client = self.update_client or await asyncio.to_thread(
                UpdateClient.from_config, self.controller.config
            )
            if client is None:
                status.update("Обновления: источник ещё не настроен. Текущая версия " + __version__)
                return
            self.update_client = client
            from .deployment import installation_root, read_pointer

            installed = installation_root()
            if installed:
                client.current = read_pointer(installed)
            release = await asyncio.to_thread(client.check)
            self.update_release = release
            if release:
                status.update("Доступно обновление " + release.version)
                if len(self.screen_stack) == 1:
                    from .deployment import installation_root

                    root = installation_root()
                    apply_update = None
                    if root:
                        from .update_install import UpdateInstaller

                        installer = UpdateInstaller(self.controller, root, client)
                        apply_update = installer.apply
                    self.push_screen(UpdateScreen(client, release, apply_update))
            else:
                status.update("Установлена последняя версия · " + client.current)
        except UpdateError as error:
            status.update("Обновления: " + str(error))
        except Exception:
            status.update("Не удалось проверить обновления. Можно повторить позже.")
        finally:
            self.checking_updates = False
            button.disabled = False
            self.update_activity()

    def action_tab(self, tab):
        self.query_one("#tabs", TabbedContent).active = tab

    async def action_refresh(self):
        await self.refresh_status()

    def message(self, value):
        self.query_one("#notice", Static).update(value)

    def update_attention(self):
        reasons = attention_reasons(self.snapshot_value)
        if self.read_error:
            reasons["home"] = self.read_error
        if self.action_error:
            reasons["journal"] = self.action_error
        tabs = self.query_one("#tabs", TabbedContent)
        for ident, title in {
            "home": "Главная",
            "storage": "Хранилище",
            "zrok": "zrok2",
            "access": "Доступ",
            "journal": "Журнал",
        }.items():
            label = Text(title)
            if ident in reasons:
                label.append("  !", style="bold #ff5252")
            tab = tabs.get_tab(ident)
            tab.label = label
            tab.tooltip = reasons.get(ident)
        warning = self.query_one("#attention", Static)
        warning.update("\n".join("! " + reason for reason in reasons.values()))
        warning.display = bool(reasons)

    def update_activity(self):
        self.query_one("#activity", LoadingIndicator).display = (
            self.busy
            or self.checking_network
            or self.checking_updates
            or self.snapshot_value.get("state") in {"starting", "stopping"}
        )

    async def refresh_status(self):
        if self.refreshing:
            return
        self.refreshing = True
        try:
            value = await asyncio.to_thread(self.controller.snapshot)
            self.snapshot_value = value
            self.read_error = None
            self.update_attention()
            self.update_activity()
            state = value["state"]
            names = {
                "unconfigured": "Настройте свой сервер",
                "stopped": "Сервер остановлен",
                "starting": "Сервер запускается",
                "running": "Сервер работает",
                "stopping": "Сервер завершает текущие запросы",
                "unmanaged": "Выбранный порт занят процессом без подключения к панели",
            }
            self.query_one("#state", Static).update(names.get(state, state))
            configured, active = (
                state != "unconfigured",
                state in {"running", "starting", "stopping", "unmanaged"},
            )
            self.query_one("#summary", Static).update(
                f"{value.get('name', 'Cloud Storage')}\nСайт: {value.get('url', '')}\nАккаунтов: {value.get('total_users', '—')}  ·  С действующим входом: {value.get('sessions', '—')}  ·  Файлы: {human_size(value.get('used', 0))}"
                if configured
                else "Выберите папки на своих дисках. Учётные данные других установок не используются."
            )
            network = value.get("network", {})
            mesh = value.get("mesh")
            self.query_one("#home-mesh", Static).update(
                f"Общая сеть: {'подключён' if mesh['status'] == 'connected' else 'начальные узлы не опубликованы' if mesh['status'] == 'unconfigured' else 'подключаюсь автоматически'} · связей {len(mesh['relays'])} · обслуживаю {len(mesh['served_nodes'])} узлов\nПомощь сети: {human_size(mesh['relay_bytes_today'])} / {human_size(mesh['relay_daily_limit'])} за день · предел {human_size(mesh['relay_bytes_per_second'])}/с"
                if mesh
                else ""
            )
            relay = value.get("public_tunnel")
            self.query_one("#home-network", Static).update(
                (relay["detail"] + "\n" + relay["limits"])
                if relay
                else "Интернет (последняя проверка): " + network.get("title", "не проверен")
            )
            self.query_one("#network-detail", Static).update(
                network.get("title", "Не проверен")
                + "\n"
                + network.get("detail", "")
                + ("\nПроверено: " + network["checked_at"] if network.get("checked_at") else "")
            )
            settings_locked = state in {"running", "starting", "stopping"}
            network_account = value.get("network_account", {})
            if network_account.get("status") == "linked":
                network_text = "Привязан · " + network_account.get("url", "")
            elif network_account.get("user_code"):
                network_text = (
                    "Откройте "
                    + network_account.get("verification_url", "")
                    + " · код "
                    + network_account["user_code"]
                )
            else:
                network_text = (
                    "Общая сеть ещё не настроена оператором. Привязка не создаёт публичный шлюз."
                )
            self.query_one("#network-account", Static).update(network_text)
            zrok = value.get("zrok")
            if zrok:
                self.query_one("#zrok-status", Static).update(
                    f"zrok2 {zrok['version']}: {'установлен' if zrok['installed'] else 'не установлен'} · аккаунт: {'подключён' if zrok['account_ready'] else 'не подключён'}"
                )
                revision_zrok = tuple(zrok.get(k) for k in ["api", "namespace", "name", "enabled"])
                if revision_zrok != self.zrok_revision:
                    for field in ["api", "namespace", "name"]:
                        self.query_one("#zrok-" + field, Input).value = zrok[field]
                    self.query_one("#zrok-auto", Checkbox).value = zrok["enabled"]
                    self.zrok_revision = revision_zrok
            for name in ["install", "enable", "save", "reserve"]:
                self.query_one("#zrok-" + name, Button).disabled = (
                    not configured or settings_locked or self.busy
                )
            self.query_one("#zrok-start", Button).disabled = (
                not zrok
                or not zrok.get("installed")
                or not zrok.get("account_ready")
                or settings_locked
                or self.busy
            )
            policy = value.get("mesh_policy")
            revision = tuple(policy.values()) if policy else None
            if policy and revision != self.mesh_revision:
                self.query_one("#mesh-help", Checkbox).value = policy["help_network"]
                self.query_one("#mesh-rate", Input).value = str(
                    policy["relay_bytes_per_second"] // 1024**2
                )
                self.query_one("#mesh-daily", Input).value = str(
                    policy["relay_daily_bytes"] // 1024**3
                )
                self.mesh_revision = revision
            for ident, disabled in {
                "setup": configured or self.busy,
                "start": not configured or active or self.busy or self.update_recovery_failed,
                "publish": not configured or active or self.busy or self.update_recovery_failed,
                "stop": state not in {"running", "starting"} or self.busy,
                "add-volume": not configured or settings_locked or self.busy,
                "remove-volume": not configured or settings_locked or self.busy,
                "save-access": not configured or settings_locked or self.busy,
                "user-access": state != "running" or self.busy,
                "diagnose": self.checking_network,
                "save-mesh": not policy or settings_locked or self.busy,
            }.items():
                self.query_one("#" + ident, Button).disabled = disabled
            table = self.query_one("#transfers", DataTable)
            table.clear()
            for item in value.get("transfers", []):
                percent = item["received"] / item["size"] * 100 if item["size"] else 100
                table.add_row(
                    Text(item["name"]),
                    human_size(item["received"]),
                    human_size(item["size"]),
                    f"{percent:.0f}%",
                    key=item["id"],
                )
            volumes = self.query_one("#volumes", DataTable)
            selected = volumes.cursor_row
            volumes.clear()
            for item in value.get("volumes", []):
                volumes.add_row(
                    Text(item["path"]),
                    "Доступен" if item["online"] else "Не подключён",
                    human_size(item["free"]),
                    human_size(item["total"]),
                    key=item["path"],
                )
            if volumes.row_count:
                volumes.move_cursor(row=min(selected, volumes.row_count - 1))
            users = value.get("users", [])
            revision = tuple(
                (
                    item["id"],
                    item["enabled"],
                    item["verified"],
                    item["email"],
                    item.get("approved", 1),
                )
                for item in users
            )
            if revision != self.users_revision:
                user_table = self.query_one("#users", DataTable)
                selected_id = (
                    self.users_rows[user_table.cursor_row]["id"]
                    if self.users_rows and user_table.cursor_row < len(self.users_rows)
                    else None
                )
                user_table.clear()
                for item in users:
                    user_table.add_row(
                        Text(item["email"]),
                        "Подтверждена" if item["verified"] else "Ожидает письма",
                        (
                            "Отключён"
                            if not item["enabled"]
                            else "Ожидает одобрения"
                            if not item.get("approved", 1) and item["verified"]
                            else "Ожидает почты"
                            if not item.get("approved", 1)
                            else "Открыт"
                        ),
                        key=item["id"],
                    )
                if selected_id:
                    for index, item in enumerate(users):
                        if item["id"] == selected_id:
                            user_table.move_cursor(row=index)
                self.users_rows, self.users_revision = users, revision
            access = (
                value.get("url"),
                value.get("signup"),
                value.get("access_mode", "open"),
                value.get("quota"),
                value.get("mail_config"),
                value.get("port"),
            )
            if configured and access != self.access_revision:
                self.query_one("#public-url", Input).value = value["url"]
                self.query_one("#listen-port", Input).value = str(value.get("port", 8800))
                self.query_one("#mail-config", Input).value = value.get("mail_config", "")
                self.query_one("#signup", Checkbox).value = value["signup"]
                self.query_one("#access-mode", Select).value = value.get("access_mode", "open")
                self.query_one("#quota", Input).value = (
                    str(value["quota"] // 1024**3) if value.get("quota") is not None else ""
                )
                self.access_revision = access
            log = await asyncio.to_thread(self.controller.journal)
            if self.action_error:
                log += "\nПанель: " + self.action_error
            if log != self.last_log:
                widget = self.query_one("#events", Log)
                widget.clear()
                widget.write_lines(log.splitlines())
                self.last_log = log
        except Exception as error:
            self.read_error = "Не удалось прочитать состояние: " + str(error)
            self.update_attention()
            self.message("Не удалось прочитать состояние: " + str(error))
        finally:
            self.refreshing = False

    def perform(self, function, success):
        if self.busy:
            return
        self.busy = True
        self.action_error = None
        self.update_activity()
        self.update_attention()
        self.message("Выполняю…")

        async def work():
            try:
                await asyncio.to_thread(function)
                self.message(success)
            except Exception as error:
                self.action_error = "Не удалось выполнить действие: " + str(error)
                self.message("Не удалось выполнить действие: " + str(error))
            finally:
                self.busy = False
                self.update_activity()
                await self.refresh_status()

        self.run_worker(work(), group="owner-action", exclusive=True)

    def auto_pair_network(self, descriptor):
        async def work():
            try:
                result = await asyncio.to_thread(self.controller.pair_network, descriptor or None)
                await self.refresh_status()
                if result.get("verification_url"):
                    import webbrowser

                    await asyncio.to_thread(webbrowser.open, result["verification_url"])
                self.message("Подтвердите код в кабинете. Ожидаю привязку…")
                for _ in range(120):
                    await asyncio.sleep(5)
                    from .network_client import NetworkClient, NetworkUnavailable

                    settings = await asyncio.to_thread(lambda: self.controller.profile()[0])
                    client = NetworkClient(settings.directory)
                    try:
                        linked = await asyncio.to_thread(client.poll)
                    except NetworkUnavailable as error:
                        if error.status in {403, 409}:
                            raise
                        self.message("Сервис подключения недоступен. Повторяю проверку…")
                        continue
                    if linked:
                        self.perform(
                            self.controller.finish_network,
                            "Сервер привязан, zrok установлен и настроен",
                        )
                        return
                self.message("Код истёк. Нажмите «Привязать сервер», чтобы получить новый")
            except Exception as error:
                self.message("Подключение не завершено: " + str(error))

        self.run_worker(work(), group="network-pair", exclusive=True)

    def on_button_pressed(self, event):
        ident = event.button.id
        if ident == "check-updates":
            self.run_worker(self.check_updates(), group="update-check", exclusive=True)
        elif ident == "network-pair":
            descriptor = self.query_one("#network-service", Input).value.strip()
            self.auto_pair_network(descriptor)
        elif ident == "network-finish":
            self.perform(
                self.controller.finish_network, "Сервер привязан, zrok установлен и настроен"
            )
        elif ident == "zrok-account":
            import webbrowser

            config = self.snapshot_value.get("zrok") or {}
            webbrowser.open(
                config.get("api")
                if config.get("service_kind") == "self-hosted"
                else "https://myzrok.io"
            )
        elif ident == "zrok-save":
            values = {
                "enabled": self.query_one("#zrok-auto", Checkbox).value,
                **{
                    k: self.query_one("#zrok-" + k, Input).value.strip()
                    for k in ["api", "namespace", "name"]
                },
            }
            self.perform(
                lambda: self.controller.configure_zrok("save", **values),
                "Настройки zrok2 сохранены",
            )
        elif ident in {"zrok-install", "zrok-enable", "zrok-reserve"}:
            action = ident.removeprefix("zrok-")
            values = {}
            if action == "enable":
                values["token"] = self.query_one("#zrok-token", Input).value.strip()
                self.query_one("#zrok-token", Input).value = ""
            self.perform(lambda: self.controller.configure_zrok(action, **values), "zrok2: готово")
        elif ident == "zrok-start":
            self.perform(lambda: self.controller.start(zrok=True), "Публичный HTTPS zrok2 проверен")
        elif ident == "setup":
            self.push_screen(
                Setup(self.controller.config, self.default_mail),
                lambda saved: self.run_worker(self.refresh_status()) if saved else None,
            )
        elif ident == "start":
            self.perform(self.controller.start, "Сервер запущен фоном. Панель можно закрыть.")
        elif ident == "publish":
            self.push_screen(
                Confirm(
                    "Открыть временный HTTPS через localhost.run? Файлы остаются на выбранных дисках. Адрес меняется, пропускная способность общая. Посредник завершает HTTPS и может видеть передаваемые данные. При смене адреса потребуется войти заново."
                ),
                lambda yes: (
                    self.perform(
                        lambda: self.controller.start(public=True),
                        "Публичный HTTPS проверен. Адрес показан на главной.",
                    )
                    if yes
                    else None
                ),
            )
        elif ident == "stop":
            self.push_screen(
                Confirm(
                    "Остановить сервер? Новые подключения прекратятся, текущие запросы завершаются штатно."
                ),
                lambda yes: (
                    self.perform(
                        self.controller.stop,
                        "Запрошена остановка. Дождитесь статуса «Сервер остановлен».",
                    )
                    if yes
                    else None
                ),
            )
        elif ident == "diagnose":
            self.check_network()
        elif ident == "add-volume":
            value = self.query_one("#new-volume", Input).value.strip().strip('"')
            if value:
                self.perform(
                    lambda: self.controller.storage(value),
                    "Папка добавлена. Применится при запуске сервера.",
                )
        elif ident == "remove-volume":
            table = self.query_one("#volumes", DataTable)
            volumes = self.snapshot_value.get("volumes", [])
            if table.cursor_row < len(volumes):
                path = volumes[table.cursor_row]["path"]
                self.push_screen(
                    Confirm(
                        "Убрать из списка папку "
                        + path
                        + "? Это разрешено только для пустого хранилища. Сама папка не удаляется."
                    ),
                    lambda yes: (
                        self.perform(
                            lambda: self.controller.storage(path, True),
                            "Папка убрана из конфигурации.",
                        )
                        if yes
                        else None
                    ),
                )
        elif ident == "save-access":
            origin = self.query_one("#public-url", Input).value.strip()
            signup = self.query_one("#signup", Checkbox).value
            access_mode = self.query_one("#access-mode", Select).value
            mail = self.query_one("#mail-config", Input).value.strip()
            raw_quota = self.query_one("#quota", Input).value.strip()
            try:
                quota = int(raw_quota) if raw_quota else None
                port = int(self.query_one("#listen-port", Input).value)
            except ValueError:
                self.message(
                    "Проверьте порт и лимит: нужны целые числа; лимит можно оставить пустым."
                )
                return
            self.perform(
                lambda: self.controller.save_access(origin, signup, quota, mail, port, access_mode),
                "Настройки сохранены. Изменение адреса само по себе не публикует сервер.",
            )
        elif ident == "save-mesh":
            try:
                rate = int(self.query_one("#mesh-rate", Input).value)
                daily = int(self.query_one("#mesh-daily", Input).value)
            except ValueError:
                self.message("Укажите целые числа для скорости и дневного трафика.")
                return
            enabled = self.query_one("#mesh-help", Checkbox).value
            self.perform(
                lambda: self.controller.save_mesh(enabled, rate, daily),
                "Лимиты помощи сети сохранены. Применятся при запуске.",
            )
        elif ident == "user-access":
            index = self.query_one("#users", DataTable).cursor_row
            if index < len(self.users_rows):
                user = dict(self.users_rows[index])
                enabled = not bool(user["enabled"]) or not bool(user.get("approved", 1))
                message = (
                    ("Разрешить доступ " if enabled else "Отключить доступ ")
                    + user["email"]
                    + "?"
                    + (
                        ""
                        if enabled
                        else " Его сеансы будут завершены, публичные ссылки отключены."
                    )
                )
                self.push_screen(
                    Confirm(message),
                    lambda yes: (
                        self.perform(
                            lambda: self.controller.user_access(user["id"], enabled),
                            "Доступ пользователя обновлён.",
                        )
                        if yes
                        else None
                    ),
                )

    def check_network(self):
        if self.checking_network:
            return
        self.checking_network = True
        self.action_error = None
        self.update_attention()
        self.update_activity()
        self.message("Проверяю сеть. Управление сервером остаётся доступным.")

        async def work():
            try:
                await asyncio.to_thread(self.controller.diagnose)
                if not self.busy:
                    self.message("Сеть проверена. Порты и настройки роутера не изменялись.")
            except Exception as error:
                self.action_error = "Не удалось проверить сеть: " + str(error)
                self.message("Не удалось проверить сеть: " + str(error))
            finally:
                self.checking_network = False
                self.update_activity()
                await self.refresh_status()

        self.run_worker(work(), group="network-diagnosis", exclusive=True)


def launch(config, default_mail=None, initial_tab="home"):
    result = ServerPanel(config, default_mail, initial_tab=initial_tab).run()
    if result == "restart":
        import os

        from .deployment import executable, installation_root, read_pointer

        root = installation_root()
        if root:
            program = str(executable(root, read_pointer(root)))
            os.execv(program, [program, "--tui", "--config", str(config)])


def verify_interface():
    """Offline smoke check executed by the actual frozen release binary in the build."""
    import json
    import tempfile
    from pathlib import Path

    class NoNetwork:
        current = __version__

        def check(self):
            return None

    async def scenario(folder):
        config = Path(folder) / "server.json"
        app = ServerPanel(config, update_client=NoNetwork())
        async with app.run_test(size=(110, 38)) as pilot:
            await pilot.pause()
            tabs = app.query_one("#tabs", TabbedContent)
            for name in ("home", "storage", "zrok", "access", "journal"):
                assert tabs.get_tab(name).is_mounted
            app.push_screen(Setup(config))
            await pilot.pause()
            assert app.screen.query_one("#setup-roots", TextArea).is_mounted
            await pilot.press("escape")
            assert not config.exists()

    with tempfile.TemporaryDirectory(prefix="cloud-storage-interface-check-") as folder:
        asyncio.run(scenario(folder))
    print(
        json.dumps(
            {
                "interface": "ok",
                "version": __version__,
                "tabs": 5,
                "setup": True,
                "network_used": False,
            }
        )
    )
