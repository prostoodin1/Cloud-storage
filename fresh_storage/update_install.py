"""Apply a signed versioned program package, with durable commit/rollback states."""

import json
import os
import subprocess
import threading
import time

from .control import atomic_json
from .deployment import executable, extract_package, package_name, read_pointer, select_version
from .update_state import process_alive, restore, snapshot, verify_snapshot
from .updates import UpdateCancelled, UpdateError, version_tuple

TERMINAL = {"complete", "rolled_back", "cancelled"}


class Service:
    def __init__(self, controller):
        self.controller = controller
        self.owned = None

    def status(self):
        try:
            return self.controller.request("/status")
        except (OSError, ValueError, ConnectionError):
            return None

    def wait(self, predicate, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.1)
        raise UpdateError("Ожидание процесса сервера превысило допустимое время")

    def drain(self, cancel):
        status = self.status()
        if not status or "update_gate" not in status:
            raise UpdateError("Эта версия не поддерживает ожидание запросов. Остановите сервер вручную")
        self.controller.request("/pause-update", {})

        def finished():
            if cancel.is_set():
                raise UpdateCancelled("Обновление отменено до остановки сервера")
            value = self.status()
            if not value:
                raise UpdateError("Потеряно управление сервером при ожидании запросов")
            return value["update_gate"]["paused"] and not value["update_gate"]["active_requests"]

        self.wait(finished, 180)

    def stop(self):
        runtime = self.controller.runtime()
        if runtime is None:
            return
        pid = runtime["pid"]
        try:
            self.controller.request("/stop", {})
        except (OSError, ValueError, ConnectionError):
            if self.owned and self.owned.pid == pid and self.owned.poll() is None:
                self.owned.terminate()  # Only the exact process spawned by this transaction.
            elif process_alive(pid):
                raise UpdateError("Сервер не подтвердил штатную остановку") from None
        self.wait(lambda: not process_alive(pid))

    def start(self, program, version, *, probe=True):
        log = self.controller.config.parent / ".updates" / "service-update.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        command = [str(program), "--config", str(self.controller.config), "--managed"]
        if probe:
            command.append("--update-probe")
        with log.open("ab") as stream:
            self.owned = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}),
            )

        def ready():
            if self.owned.poll() is not None:
                raise UpdateError("Новая программа не запустилась")
            status = self.status()
            if not status or status.get("version") != version or status.get("state") != "running":
                return False
            if probe and not status.get("update_gate", {}).get("paused"):
                raise UpdateError("Проверяемая программа не закрыла доступ на время обновления")
            return self.controller.runtime().get("pid") == self.owned.pid

        try:
            self.wait(ready)
        except BaseException:
            if self.owned.poll() is None:
                self.owned.terminate()
                self.owned.wait(timeout=10)
            raise

    def resume(self):
        self.controller.request("/resume-update", {})
        self.wait(lambda: (self.status() or {}).get("update_gate", {}).get("paused") is False, 30)


def check_program(program, version):
    try:
        result = subprocess.run(
            [str(program), "--version"], capture_output=True, timeout=20,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
        if result.returncode or result.stdout.decode("utf-8").strip().split()[-1] != version:
            raise UpdateError("Версия программы не совпадает с подписанным выпуском")
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        raise UpdateError("Проверка исполняемого файла обновления не прошла") from None


class UpdateInstaller:
    def __init__(self, controller, root, client, *, service=None, checker=check_program):
        self.controller, self.root, self.client = controller, root.resolve(), client
        self.service = service or Service(controller)
        self.checker = checker
        self.journal = controller.config.parent / ".updates" / "apply-job.json"
        read_pointer(self.root)

    def write(self, job, phase, progress):
        atomic_json(self.journal, {**job, "phase": phase})
        job["phase"] = phase
        progress(phase)

    def apply(self, release, directory, progress=lambda _: None, cancel=None):
        cancel = cancel or threading.Event()
        with self.controller.launch_guard():
            self._recover(progress)
            self.client.verify_download(release, directory)
            old = read_pointer(self.root)
            if version_tuple(release.version) <= version_tuple(old):
                raise UpdateError("Эта версия уже выбрана для запуска")
            packages = [item for item in release.files if item.name == package_name(release.version)]
            if len(packages) != 1:
                raise UpdateError("В выпуске нет пакета для обновления Windows x64")
            configured = self.controller.config.exists()
            if configured:
                self.controller.profile()  # Validate the old profile before any change.
            old_status = self.service.status() if configured else None
            was_running = bool(old_status)
            if old_status and "update_gate" not in old_status:
                raise UpdateError("Остановите сервер прежней версии вручную перед этим обновлением")
            if old_status and old_status.get("version") != old:
                raise UpdateError("Остановите прежний фоновый сервер перед обновлением выбранной версии")
            job = {
                "format": 1, "root": str(self.root), "config": str(self.controller.config),
                "old": old, "new": release.version, "backup": None,
                "configured": configured, "was_running": was_running,
            }
            self.write(job, "preparing", progress)
            try:
                candidate = extract_package(
                    self.root, release.version, directory / packages[0].name,
                    components=(executable(self.root, old).parent / "components").is_dir(),
                )
                self.checker(candidate, release.version)
                if cancel.is_set():
                    raise UpdateCancelled("Обновление отменено")
                if was_running:
                    self.write(job, "draining", progress)
                    self.service.drain(cancel)
                    self.write(job, "stopping", progress)
                    self.service.stop()
                if configured:
                    self.write(job, "backing_up", progress)
                    saved = snapshot(self.controller, _locked=True)
                    job["backup"] = str(saved)
                    self.write(job, "backed_up", progress)
                    self.write(job, "probing", progress)
                    self.service.start(candidate, release.version)
                # The candidate is paused: no customer write can race a possible rollback.
                select_version(self.root, release.version)
                self.write(job, "committed", progress)
                if configured:
                    self.service.resume()
                    if not was_running:
                        self.service.stop()  # Preserve an explicitly stopped server.
                self.write(job, "complete", progress)
                return candidate
            except BaseException as error:
                if job["phase"] in {"committed", "complete"}:
                    raise UpdateError("Версия обновлена; требуется завершить запуск сервера") from error
                try:
                    self._rollback(job, progress)
                except BaseException as rollback_error:
                    self.write(job, "rollback_failed", progress)
                    raise UpdateError("Автоматическое восстановление не завершено. Резервная копия сохранена") from rollback_error
                if isinstance(error, UpdateCancelled):
                    raise
                raise UpdateError("Новая версия не прошла проверку. Предыдущая версия восстановлена") from error

    def _rollback(self, job, progress):
        backup = job.get("backup")
        status = self.service.status() if job["configured"] else None
        if backup:
            from pathlib import Path

            verify_snapshot(self.controller, Path(backup))
            if status:
                if not status.get("update_gate", {}).get("paused"):
                    raise UpdateError("Сервер принимает данные: восстановление базы остановлено")
                self.service.stop()
            self.write(job, "rolling_back", progress)
            restore(self.controller, Path(backup), _locked=True)
        select_version(self.root, job["old"])
        if job["was_running"]:
            if not self.service.status():
                self.service.start(executable(self.root, job["old"]), job["old"])
            self.write(job, "rolled_back", progress)  # Durable before reopening access.
            if (self.service.status() or {}).get("update_gate", {}).get("paused"):
                self.service.resume()
        else:
            self.write(job, "rolled_back", progress)

    def recover(self, progress=lambda _: None):
        with self.controller.launch_guard():
            return self._recover(progress)

    def _recover(self, progress):
        if not self.journal.exists():
            return
        try:
            if self.journal.stat().st_size > 8192:
                raise ValueError
            job = json.loads(self.journal.read_text())
            if not isinstance(job, dict):
                raise ValueError
            if job.get("format") == 1 and job.get("phase") == "complete":
                return  # A completed update cache may travel with a copied server profile.
            if (job["format"] != 1 or job["root"] != str(self.root)
                    or job["config"] != str(self.controller.config)):
                raise ValueError
            version_tuple(job["old"])
            version_tuple(job["new"])
            if (job["phase"] not in {"preparing", "draining", "stopping", "backing_up", "backed_up",
                                     "probing", "committed", "rolling_back", "rolled_back", "rollback_failed"}
                    or type(job["configured"]) is not bool or type(job["was_running"]) is not bool
                    or (job["backup"] is not None and not isinstance(job["backup"], str))
                    or read_pointer(self.root) not in {job["old"], job["new"]}):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            raise UpdateError("Повреждён журнал обновления; автоматический запуск остановлен") from None
        if job["phase"] == "complete":
            return
        if job["phase"] in {"committed", "rolled_back"}:
            version = job["new"] if job["phase"] == "committed" else job["old"]
            select_version(self.root, version)
            if job["configured"]:
                status = self.service.status()
                if not status and job["was_running"]:
                    self.service.start(executable(self.root, version), version)
                    status = self.service.status()
                if status and status.get("update_gate", {}).get("paused"):
                    self.service.resume()
                if not job["was_running"] and status:
                    self.service.stop()
            if job["phase"] == "committed":
                self.write(job, "complete", progress)
            return
        self._rollback(job, progress)
