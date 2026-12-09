from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QThreadPool, QTimer
from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout

from cloud_storage.ui.update_page import _Task
from cloud_storage.updates import UpdateInfo, UpdateService, is_frozen_windows


class StartupUpdate(QDialog):
    """Check signed releases before the client starts transfers or mounts drives."""

    def __init__(self, service: UpdateService) -> None:
        super().__init__()
        self.service = service
        self.preferences = service.load_preferences()
        self.installing = False
        self.skipped = False
        self.tasks: set[_Task] = set()
        self.setWindowTitle("Cloud Storage — обновление")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        self.status = QLabel("Проверяем обновления…")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.proceed = QPushButton("Продолжить без обновления")
        self.proceed.clicked.connect(self.reject)
        layout.addWidget(self.proceed)
        self.start_timer = QTimer(self)
        self.start_timer.setSingleShot(True)
        self.start_timer.timeout.connect(self.check)
        self.start_timer.start(0)

    def done(self, result: int) -> None:
        self.start_timer.stop()
        super().done(result)

    def reject(self) -> None:
        # Workers may still finish after a network timeout or an explicit skip.
        # Their results must never install an update after the workspace opens.
        self.skipped = True
        super().reject()

    def run_task(self, function: Callable[[], Any], done: Callable[[Any], None]) -> None:
        task = _Task(function)
        self.tasks.add(task)
        task.signals.success.connect(lambda value: None if self.skipped else done(value))
        task.signals.failure.connect(self.failed)
        task.signals.success.connect(lambda _: self.tasks.discard(task))
        task.signals.failure.connect(lambda _: self.tasks.discard(task))
        QThreadPool.globalInstance().start(task)

    def check(self) -> None:
        self.run_task(lambda: self.service.list_versions(self.preferences.channel), self.checked)

    def checked(self, versions: list[UpdateInfo]) -> None:
        info = next((item for item in versions if item.newer_than_current), None)
        if info is None:
            self.accept()
            return
        self.status.setText(f"Скачиваем версию {info.version} и проверяем подпись и SHA-256…")
        self.run_task(lambda: self.service.download(info), lambda path: self.downloaded(info, path))

    def downloaded(self, info: UpdateInfo, path: Path) -> None:
        if self.preferences.policy != "install":
            self.accept()
            return
        try:
            self.service.launch_installer(path, info)
        except Exception as error:
            self.failed(str(error))
            return
        self.installing = True
        self.accept()

    def failed(self, message: str) -> None:
        if not self.skipped:
            self.status.setText(f"Обновление не выполнено: {message}\nМожно продолжить работу.")


def check_before_start(service: UpdateService) -> bool:
    if not is_frozen_windows() or service.load_preferences().policy == "manual":
        return True
    gate = StartupUpdate(service)
    gate.exec()
    # Keep a skipped dialog and its signal receivers alive until workers end.
    # Its parentless lifetime otherwise ends while a download is in progress.
    _pending.append(gate)
    return not gate.installing


_pending: list[StartupUpdate] = []
