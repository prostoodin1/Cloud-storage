from __future__ import annotations

import faulthandler
import logging
import os
import sys
import threading
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType


class ClientDiagnostics:
    """Keep local evidence when a windowed build has no console."""

    def __init__(self, data_directory: Path) -> None:
        directory = data_directory / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        self.logger = logging.getLogger(f"cloud-storage.client.runtime.{id(self)}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.handler = RotatingFileHandler(
            directory / "client-runtime.log", maxBytes=2 * 1024**2, backupCount=1,
            encoding="utf-8",
        )
        self.handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        self.logger.addHandler(self.handler)
        try:
            self.fault_file = (directory / "client-native-fault.log").open("a", encoding="utf-8")
            self.owns_fault_handler = not faulthandler.is_enabled()
            if self.owns_fault_handler:
                faulthandler.enable(file=self.fault_file, all_threads=True)
        except (OSError, RuntimeError):
            if hasattr(self, "fault_file"):
                self.fault_file.close()
            self.logger.removeHandler(self.handler)
            self.handler.close()
            raise
        self.previous_python_hook = sys.excepthook
        self.previous_thread_hook = threading.excepthook
        self.python_hook = self._python_exception
        self.thread_hook = self._thread_exception
        sys.excepthook = self.python_hook
        threading.excepthook = self.thread_hook
        self.event(f"process_started pid={os.getpid()} parent_pid={os.getppid()}")

    def event(self, message: str) -> None:
        self.logger.info(message)

    def _python_exception(self, kind, value, traceback) -> None:
        self.logger.error("uncaught_python_exception", exc_info=(kind, value, traceback))
        self.previous_python_hook(kind, value, traceback)

    def _thread_exception(self, arguments) -> None:
        self.logger.error("uncaught_thread_exception", exc_info=(
            arguments.exc_type, arguments.exc_value, arguments.exc_traceback,
        ))
        self.previous_thread_hook(arguments)

    def __enter__(self) -> ClientDiagnostics:
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None,
                 traceback: TracebackType | None) -> None:
        if kind is not None:
            self.logger.error("main_failed", exc_info=(kind, value, traceback))
        self.event("main_finished")
        if sys.excepthook is self.python_hook:
            sys.excepthook = self.previous_python_hook
        if threading.excepthook is self.thread_hook:
            threading.excepthook = self.previous_thread_hook
        if self.owns_fault_handler:
            faulthandler.disable()
        self.fault_file.close()
        self.logger.removeHandler(self.handler)
        self.handler.close()


@contextmanager
def client_diagnostics(data_directory: Path):
    try:
        diagnostics = ClientDiagnostics(data_directory)
    except (OSError, RuntimeError):
        # A read-only or full log directory must not prevent client startup.
        yield None
        return
    with diagnostics:
        yield diagnostics
