"""Per-file download progress in the terminal, driven by real network bytes."""

import asyncio
import threading
import time

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Label, LoadingIndicator, ProgressBar, Static

from .deployment import package_name
from .updates import UpdateCancelled, UpdateError


def size(value):
    for unit in ("Б", "КиБ", "МиБ", "ГиБ"):
        if value < 1024 or unit == "ГиБ":
            return f"{value:.1f} {unit}"
        value /= 1024


class UpdateScreen(ModalScreen):
    BINDINGS = [("escape", "close", "Позже"), ("q", "close", "Закрыть"),
                Binding("ctrl+q", "close", show=False, priority=True)]
    DEFAULT_CSS = """
    UpdateScreen { align: center middle; background: #000000aa; }
    #update-box { width: 90; max-width: 95%; max-height: 95%; height: auto;
        border: round #bdf05b; padding: 1 2; background: #000000; }
    .update-title { color: #bdf05b; text-style: bold; margin-bottom: 1; }
    .update-file { height: auto; margin: 1 0 0 0; }
    .update-row { height: 1; }
    .update-spinner { width: 5; height: 1; margin-right: 1; color: #bdf05b; visibility: hidden; }
    .update-name { width: 1fr; }
    .update-bytes { color: #b6c7ad; height: auto; }
    .update-bar { height: 1; }
    #update-result { height: auto; margin-top: 1; }
    #update-result.error, .update-bytes.error { color: #ff6b6b; }
    #update-buttons { height: auto; min-height: 3; margin-top: 1; }
    #update-buttons Button { margin-right: 1; }
    #update-install { display: none; }
    #update-reopen, #install-activity { display: none; }
    #install-activity { height: 1; color: #bdf05b; }
    """

    def __init__(self, client, release, apply_update=None):
        super().__init__()
        self.client, self.release = client, release
        self.cancel = threading.Event()
        self.downloading = False
        self.applying = False
        self.apply_update = apply_update
        self.directory = None
        self.rows = {item.name: index for index, item in enumerate(release.files)}

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="update-box"):
            yield Label(f"Доступна версия {self.release.version}", classes="update-title")
            yield Static("Скачивание не останавливает сервер. Настройки и файлы сохраняются.")
            for index, item in enumerate(self.release.files):
                with Horizontal(classes="update-row update-file"):
                    yield LoadingIndicator(id=f"spin-{index}", classes="update-spinner")
                    yield Static(item.name, classes="update-name", markup=False)
                yield ProgressBar(total=max(1, item.size), show_eta=False, id=f"bar-{index}", classes="update-bar")
                yield Static(f"Ожидает · 0 Б / {size(item.size)}", id=f"bytes-{index}", classes="update-bytes")
            yield Static("Подпись списка проверена. Каждый файл будет проверен по SHA-256.", id="update-result", markup=False)
            yield LoadingIndicator(id="install-activity")
            with Horizontal(id="update-buttons"):
                yield Button("Скачать обновление", id="update-download", variant="primary")
                yield Button("Установить", id="update-install", variant="primary")
                yield Button("Новая панель", id="update-reopen", variant="primary")
                yield Button("Позже", id="update-close")

    def progress(self, item, phase, received, speed):
        if not self.is_mounted:
            return
        index = self.rows[item.name]
        self.query_one(f"#spin-{index}", LoadingIndicator).styles.visibility = (
            "visible" if phase in {"downloading", "verifying"} else "hidden"
        )
        self.query_one(f"#bar-{index}", ProgressBar).update(
            progress=1 if item.size == 0 and phase == "complete" else received
        )
        label = {
            "downloading": "Скачивание", "verifying": "Проверка SHA-256",
            "complete": "✓ SHA-256 совпала", "failed": "! Ошибка", "cancelled": "Отменено",
        }[phase]
        rate = f" · {size(speed)}/с" if speed else ""
        self.query_one(f"#bytes-{index}", Static).update(
            f"{label} · {size(received)} / {size(item.size)}{rate}"
        )
        self.query_one(f"#bytes-{index}", Static).set_class(phase == "failed", "error")

    def action_close(self):
        if self.applying:
            return  # Complete the commit or rollback before leaving this dialog.
        if self.downloading:
            self.cancel.set()
            self.query_one("#update-result", Static).update("Отменяю загрузку…")
            self.query_one("#update-close", Button).disabled = True
        else:
            self.dismiss()

    def on_unmount(self):
        self.cancel.set()

    def on_button_pressed(self, event):
        event.stop()
        if event.button.id == "update-close":
            self.action_close()
        elif event.button.id == "update-reopen":
            self.app.exit(result="restart")
        elif event.button.id == "update-install" and not self.applying:
            self.applying = True
            self.query_one("#install-activity", LoadingIndicator).display = True
            event.button.disabled = True
            self.query_one("#update-close", Button).disabled = True
            self.run_worker(self.install(), group="update-install", exclusive=True)
        elif event.button.id == "update-download" and not self.downloading:
            self.downloading = True
            self.cancel.clear()
            event.button.disabled = True
            self.query_one("#update-close", Button).label = "Отменить"
            for index, item in enumerate(self.release.files):
                self.query_one(f"#bar-{index}", ProgressBar).update(progress=0)
                self.query_one(f"#bytes-{index}", Static).update(f"Ожидает · 0 Б / {size(item.size)}")
            self.query_one("#update-result", Static).update("Получаю файлы обновления…")
            self.query_one("#update-result", Static).remove_class("error")
            self.run_worker(self.download(), group="update-download", exclusive=True)

    async def download(self):
        last_tick = 0

        def report(item, phase, received, speed):
            nonlocal last_tick
            tick = time.monotonic()
            if phase != "downloading" or received == 0 or tick - last_tick >= 0.08:
                last_tick = tick
                self.app.call_from_thread(self.progress, item, phase, received, speed)

        try:
            self.directory = await asyncio.to_thread(self.client.download, self.release, report, self.cancel)
            self.query_one("#update-result", Static).update(
                "✓ Все файлы получены и проверены. Обновление подготовлено; текущая версия не заменялась."
            )
            self.query_one("#update-download", Button).display = False
            self.query_one("#update-install", Button).display = bool(
                self.apply_update and any(item.name == package_name(self.release.version) for item in self.release.files)
            )
        except UpdateCancelled:
            self.query_one("#update-result", Static).update("Загрузка отменена. Рабочая версия не изменена.")
        except UpdateError as error:
            self.query_one("#update-result", Static).update("! " + str(error))
            self.query_one("#update-result", Static).add_class("error")
        except asyncio.CancelledError:
            self.cancel.set()
            raise
        except Exception:
            self.query_one("#update-result", Static).update("! Не удалось скачать обновление. Можно повторить.")
            self.query_one("#update-result", Static).add_class("error")
        finally:
            self.downloading = False
            if self.is_mounted:
                self.query_one("#update-download", Button).disabled = False
                close = self.query_one("#update-close", Button)
                close.disabled, close.label = False, "Закрыть"

    async def install(self):
        labels = {
            "preparing": "Проверяю пакет и место для новой версии…",
            "draining": "Завершаю текущие запросы. Новые временно не принимаются…",
            "stopping": "Останавливаю прежний процесс…",
            "backing_up": "Сохраняю базу, настройки и идентичность…",
            "backed_up": "Резервная копия проверена…",
            "probing": "Проверяю новую версию с закрытым доступом к данным…",
            "committed": "Переключаю программу и открываю доступ…",
            "complete": "✓ Обновление установлено. Откройте новую панель, чтобы обновить её интерфейс.",
            "rolling_back": "Возвращаю прежнюю версию и настройки…",
            "rolled_back": "Предыдущая версия восстановлена.",
            "rollback_failed": "! Восстановление требует внимания; резервная копия сохранена.",
        }

        def display(phase):
            if self.is_mounted:
                self.query_one("#update-result", Static).update(labels.get(phase, phase))

        def report(phase):
            try:
                self.app.call_from_thread(display, phase)
            except RuntimeError:
                pass  # Finish the transaction even if the terminal has been closed.

        try:
            await asyncio.to_thread(self.apply_update, self.release, self.directory, report)
            self.query_one("#update-install", Button).display = False
            self.query_one("#update-reopen", Button).display = True
        except UpdateError as error:
            self.query_one("#update-result", Static).update("! " + str(error))
            self.query_one("#update-result", Static).add_class("error")
        finally:
            self.applying = False
            if self.is_mounted:
                self.query_one("#install-activity", LoadingIndicator).display = False
                self.query_one("#update-close", Button).disabled = False
                self.query_one("#update-install", Button).disabled = False
