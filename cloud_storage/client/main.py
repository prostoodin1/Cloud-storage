from __future__ import annotations

import os
import sys

from PySide6.QtCore import Qt, QThreadPool, QTimer
from PySide6.QtWidgets import QApplication

from cloud_storage.client.window import ClientWindow
from cloud_storage.client.settings import ClientSettingsStore
from cloud_storage.client.windows_session import relaunch_as_desktop_user
from cloud_storage.single_instance import SingleInstance
from cloud_storage.ui.theme import apply_theme
from cloud_storage.ui.startup_update import check_before_start
from cloud_storage.updates import UpdateService


def _activate(window: ClientWindow) -> None:
    window.showNormal()
    window.show()
    window.raise_()
    window.activateWindow()


def main() -> int:
    try:
        if relaunch_as_desktop_user():
            return 0
    except OSError:
        # A normally launched client is already in Explorer's session. If a
        # locked-down Windows policy blocks linked-token launch, keep the UI
        # usable instead of preventing the application from starting.
        pass
    QApplication.setApplicationName("Cloud Storage Desktop Client")
    QApplication.setOrganizationName("Cloud Storage")
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    QThreadPool.globalInstance().setMaxThreadCount(
        max(1, min(8, (os.cpu_count() or 2) - 1))
    )
    instance_name = "cloud-storage-desktop-client-v1"
    if "--smoke-test" in sys.argv:
        instance_name += f"-smoke-{os.getpid()}"
    instance = SingleInstance(instance_name)
    if not instance.acquire():
        return 0
    apply_theme(app)
    smoke_test = "--smoke-test" in sys.argv
    store = ClientSettingsStore()
    if not smoke_test and not check_before_start(UpdateService("client", store.data_directory)):
        instance.close()
        return 0
    window = ClientWindow(store=store, smoke_test=smoke_test)
    window.update_page.startup_timer.stop()
    instance.set_activation_handler(lambda: _activate(window))
    app.aboutToQuit.connect(instance.close)
    app.aboutToQuit.connect(window._prepare_shutdown)
    if smoke_test:
        window.reconnect_timer.stop()
        QTimer.singleShot(250, app.quit)
        return app.exec()
    if "--minimized" not in sys.argv or window.tray_icon is None:
        window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
