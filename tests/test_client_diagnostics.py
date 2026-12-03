from __future__ import annotations

import faulthandler
import sys
import threading
from types import SimpleNamespace

import pytest

from cloud_storage.client.diagnostics import ClientDiagnostics, client_diagnostics


def test_python_and_thread_errors_are_persisted_and_hooks_restored(tmp_path, monkeypatch):
    calls = []
    def python_hook(*args):
        calls.append("python")

    def thread_hook(*args):
        calls.append("thread")
    monkeypatch.setattr(sys, "excepthook", python_hook)
    monkeypatch.setattr(threading, "excepthook", thread_hook)
    monkeypatch.setattr(faulthandler, "is_enabled", lambda: True)
    with ClientDiagnostics(tmp_path) as diagnostics:
        try:
            raise RuntimeError("synthetic callback failure")
        except RuntimeError as error:
            sys.excepthook(type(error), error, error.__traceback__)
            threading.excepthook(SimpleNamespace(
                exc_type=type(error), exc_value=error, exc_traceback=error.__traceback__,
            ))
        diagnostics.event("workspace_ready")
    text = (tmp_path / "logs/client-runtime.log").read_text(encoding="utf-8")
    assert "synthetic callback failure" in text
    assert "uncaught_python_exception" in text and "uncaught_thread_exception" in text
    assert "workspace_ready" in text and "main_finished" in text
    assert calls == ["python", "thread"]
    assert sys.excepthook is python_hook and threading.excepthook is thread_hook


def test_main_failure_is_recorded_before_exception_leaves_context(tmp_path, monkeypatch):
    monkeypatch.setattr(faulthandler, "is_enabled", lambda: True)
    with pytest.raises(ValueError, match="startup failed"):
        with ClientDiagnostics(tmp_path):
            raise ValueError("startup failed")
    text = (tmp_path / "logs/client-runtime.log").read_text(encoding="utf-8")
    assert "main_failed" in text and "startup failed" in text


def test_unwritable_log_directory_does_not_block_startup(tmp_path):
    (tmp_path / "logs").write_text("not a directory", encoding="utf-8")
    with client_diagnostics(tmp_path) as diagnostics:
        assert diagnostics is None
