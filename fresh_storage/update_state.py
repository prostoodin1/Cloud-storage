"""Private, verified update snapshots. File payloads are never rolled back."""

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import stat
import uuid
from contextlib import closing, nullcontext
from pathlib import Path

from . import __version__
from .control import atomic_json
from .profile import path_from
from .updates import UpdateError

EXCLUDED = {"runtime.json", "active.json", "storage.sqlite3", "storage.sqlite3-wal", "storage.sqlite3-shm"}


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            result.update(block)
    return result.hexdigest()


def regular_tree(root):
    """Reject symlinks and Windows reparse points before copying private metadata."""
    for path in [root, *root.rglob("*")]:
        value = path.lstat()
        if stat.S_ISLNK(value.st_mode) or getattr(value, "st_file_attributes", 0) & 0x400:
            raise UpdateError("В папке настроек есть ссылка: автоматическое копирование остановлено")
        if not (stat.S_ISDIR(value.st_mode) or stat.S_ISREG(value.st_mode)):
            raise UpdateError("Неподдерживаемый файл в папке настроек")


def process_alive(pid):
    if type(pid) is not int or pid < 1:
        raise UpdateError("Некорректные сведения о процессе сервера")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: PID absent.
                return False
            raise UpdateError("Не удалось подтвердить остановку процесса сервера")
        try:
            code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                raise UpdateError("Не удалось прочитать состояние процесса сервера")
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        raise UpdateError("Не удалось подтвердить остановку процесса сервера") from None


def assert_stopped(state, port):
    runtime = state / ".server" / "runtime.json"
    if runtime.exists():
        try:
            if process_alive(json.loads(runtime.read_text())["pid"]):
                raise UpdateError("Дождитесь штатной остановки сервера перед обновлением")
        except (ValueError, KeyError, TypeError):
            raise UpdateError("Повреждён файл управления сервером") from None
    with socket.socket() as probe:
        try:
            if os.name == "nt":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", port))
        except OSError:
            raise UpdateError("Порт сервера ещё занят: обновление не начато") from None


def snapshot(controller, *, _locked=False):
    """Call only after draining/stopping the server; serialize with normal start."""
    with nullcontext() if _locked else controller.launch_guard():
        settings, _, port, _ = controller.profile()
        state = settings.directory.resolve()
        assert_stopped(state, port)
        private = state / ".server"
        regular_tree(private)
        cache = controller.config.parent / ".updates" / "transactions"
        if cache.resolve().is_relative_to(private):
            raise UpdateError("Каталог резервных копий должен быть вне служебной папки сервера")
        cache.mkdir(parents=True, exist_ok=True)
        required = sum(path.stat().st_size for path in private.rglob("*") if path.is_file())
        if shutil.disk_usage(cache).free < required + 16 * 1024**2:
            raise UpdateError("Недостаточно места для резервной копии настроек")
        folder = cache / uuid.uuid4().hex
        folder.mkdir(mode=0o700)
        try:
            shutil.copyfile(controller.config, folder / "server.json")
            saved = folder / "private"
            shutil.copytree(private, saved, ignore=lambda _, names: [
                name for name in names if name in EXCLUDED or name.endswith(".log")
            ])
            database = private / "storage.sqlite3"
            if database.exists():
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source:
                    with closing(sqlite3.connect(saved / "storage.sqlite3")) as target:
                        source.backup(target)
                        if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                            raise UpdateError("База не прошла проверку перед обновлением")
            files = {path.relative_to(folder).as_posix(): digest(path)
                     for path in folder.rglob("*") if path.is_file()}
            atomic_json(folder / "snapshot.json", {
                "format": 1, "version": __version__, "config": str(controller.config),
                "state": str(state), "port": port, "files": files,
            })
            return folder
        except BaseException:
            shutil.rmtree(folder)
            raise


def verify_snapshot(controller, folder):
    folder = Path(folder).resolve()
    cache = (controller.config.parent / ".updates" / "transactions").resolve()
    if folder.parent != cache:
        raise UpdateError("Резервная копия не принадлежит этой установке")
    regular_tree(folder)
    try:
        data = json.loads((folder / "snapshot.json").read_text())
        if data["format"] != 1 or data["config"] != str(controller.config):
            raise ValueError
        if not isinstance(data["files"], dict) or "server.json" not in data["files"]:
            raise ValueError
        actual = {p.relative_to(folder).as_posix() for p in folder.rglob("*")
                  if p.is_file() and p != folder / "snapshot.json"}
        if actual != set(data["files"]):
            raise ValueError
        for name, expected in data["files"].items():
            path = folder / name
            if not path.resolve().is_relative_to(folder) or digest(path) != expected:
                raise ValueError
        config = json.loads((folder / "server.json").read_text(encoding="utf-8-sig"))
        state = path_from(config["state"], controller.config.parent)
        if (str(state) != data["state"] or config["port"] != data["port"]
                or type(data["port"]) is not int or not 1 <= data["port"] <= 65535):
            raise ValueError
        return data
    except (OSError, ValueError, KeyError, TypeError):
        raise UpdateError("Резервная копия повреждена; восстановление не выполнялось") from None


def restore(controller, folder, *, _locked=False):
    """Restore only private metadata/config. Retain failed metadata for diagnosis."""
    folder = Path(folder).resolve()
    with nullcontext() if _locked else controller.launch_guard():
        data = verify_snapshot(controller, folder)
        state = Path(data["state"])
        assert_stopped(state, data["port"])
        private = state / ".server"
        had_private = private.exists()
        if had_private:
            regular_tree(private)
        prepared = state / (".server.restore-" + uuid.uuid4().hex)
        failed = state / (".server.failed-" + uuid.uuid4().hex)
        temporary = controller.config.with_name("server.restore-" + uuid.uuid4().hex + ".tmp")
        try:
            shutil.copytree(folder / "private", prepared)
            shutil.copyfile(folder / "server.json", temporary)
            if had_private:
                private.rename(failed)
            try:
                prepared.rename(private)
                os.replace(temporary, controller.config)
            except BaseException:
                if private.exists():
                    private.rename(state / (".server.incomplete-" + uuid.uuid4().hex))
                if had_private:
                    failed.rename(private)
                raise
            return failed if had_private else None
        finally:
            if prepared.exists():
                shutil.rmtree(prepared)
            temporary.unlink(missing_ok=True)
