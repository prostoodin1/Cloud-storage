import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from .control import atomic_json
from .database import Database
from .network import inspect_network
from .profile import change_storage, load_profile, path_from, stored_path
from .settings import Settings
from .storage import checked_directory
from .volumes import VolumePool, identifier, prepare_volume, read_marker
from .zrok import ZrokConfig


def create_profile(config, name, state, roots, port, origin, mail=None):
    config = config.resolve()
    if config.exists():
        raise ValueError("Конфигурация уже существует. Она не будет перезаписана.")
    state = state.resolve()
    roots = tuple(root.resolve() for root in roots)
    if not roots or len(set(roots)) != len(roots):
        raise ValueError("Выберите хотя бы одну отдельную папку для файлов.")
    if not name.strip() or len(name) > 80 or not 1 <= port <= 65535:
        raise ValueError("Проверьте название и порт сервера.")
    Settings(state, public_url=origin)
    for index, root in enumerate(roots):
        if (
            root == state
            or root.is_relative_to(state)
            or state.is_relative_to(root)
            or any(root.is_relative_to(old) or old.is_relative_to(root) for old in roots[:index])
        ):
            raise ValueError("Папки файлов и настроек должны быть отдельными.")
    for root in roots:
        prepare_volume(state, root)
    value = {
        "format": 1,
        "name": name.strip(),
        "state": stored_path(state, config.parent),
        "storage": [stored_path(root, config.parent) for root in roots],
        "port": port,
        "host": "127.0.0.1",
        "public_url": origin,
        "signup": True,
    }
    if mail:
        value["mail_config"] = stored_path(mail.resolve(), config.parent)
    config.parent.mkdir(parents=True, exist_ok=True)
    with config.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


class ServerController:
    def __init__(self, config):
        self.config = Path(config).resolve()
        self.panel = self.config.parent / ".cloud-storage-panel"

    def event(self, message):
        self.panel.mkdir(parents=True, exist_ok=True)
        with (self.panel / "events.log").open("a", encoding="utf-8") as stream:
            stream.write(
                datetime.now(UTC).isoformat(timespec="seconds")
                + " "
                + message.replace("\n", " ")
                + "\n"
            )

    def profile(self):
        return load_profile(self.config)

    def runtime(self):
        settings, _, _, _ = self.profile()
        path = settings.directory / ".server" / "runtime.json"
        if path.is_symlink():
            raise ValueError("Недопустимый файл управления сервером.")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if (
            not isinstance(value.get("port"), int)
            or not 1 <= value["port"] <= 65535
            or not re.fullmatch("[A-Za-z0-9_-]{43}", value.get("token", ""))
        ):
            raise ValueError("Повреждены сведения о фоновом процессе.")
        return value

    def request(self, route, body=None):
        runtime = self.runtime()
        if not runtime:
            raise ConnectionError("Фоновый сервер не запущен.")
        request = urllib.request.Request(
            f"http://127.0.0.1:{runtime['port']}" + route,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": "Bearer " + runtime["token"],
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            return json.loads(response.read(1024 * 1024))

    def snapshot(self):
        if not self.config.exists():
            return {
                "state": "unconfigured",
                "volumes": [],
                "users": [],
                "transfers": [],
                "network": self.network_cached(),
            }
        settings, _, port, mail = self.profile()
        mesh_policy = {
            "help_network": True,
            "relay_bytes_per_second": 2 * 1024**2,
            "relay_daily_bytes": 1024**3,
        }
        mesh_path = (
            settings.mesh_config or settings.directory / ".server" / "network" / "network.json"
        )
        if mesh_path.exists():
            policy = json.loads(mesh_path.read_text(encoding="utf-8"))
            mesh_policy.update({key: policy[key] for key in mesh_policy if key in policy})
        try:
            value = self.request("/status")
        except (OSError, ValueError, ConnectionError):
            value = {"state": "stopped", "users": [], "transfers": [], "sessions": 0, "used": 0}
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                    value["state"] = "unmanaged"
            except OSError:
                pass
        value.update(
            name=settings.name,
            url=value.get("url", settings.origin),
            port=port,
            signup=settings.signup,
            access_mode=settings.access_mode,
            quota=settings.quota_bytes,
            mail_configured=bool(mail or os.environ.get("SMTP_HOST")),
            mail_config=str(mail) if mail else "",
            network=self.network_cached(),
            mesh_policy=mesh_policy,
            zrok=ZrokConfig(settings.directory).snapshot(),
            network_account=self.network_account(),
        )
        volumes = []
        for root in settings.storage_directories or (settings.directory,):
            try:
                if settings.storage_directories:
                    read_marker(root, identifier(settings.directory / ".server" / "instance.id"))
                usage = shutil.disk_usage(root)
                volumes.append(
                    {
                        "path": str(root),
                        "free": usage.free,
                        "total": usage.total,
                        "online": root.is_dir(),
                    }
                )
            except (OSError, RuntimeError):
                volumes.append({"path": str(root), "online": False, "free": 0, "total": 0})
        value["volumes"] = volumes
        return value

    @contextmanager
    def launch_guard(self):
        self.panel.mkdir(parents=True, exist_ok=True)
        with (self.panel / "launch.lock").open("a+b") as stream:
            stream.seek(0, 2)
            if not stream.tell():
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                stream.seek(0)
                if os.name == "nt":
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def start(self, public=False, zrok=False):
        with self.launch_guard():
            snapshot = self.snapshot()
            use_zrok = zrok or (snapshot.get("zrok", {}).get("enabled", False) and not public)
            state = snapshot["state"]
            if state in {"running", "starting", "stopping"}:
                if use_zrok and (snapshot.get("public_tunnel") or {}).get("provider") != "zrok2":
                    raise RuntimeError("Сначала остановите сервер, затем запустите его с zrok2")
                if public and not snapshot.get("public_tunnel"):
                    raise RuntimeError(
                        "Сначала остановите локальный сервер, затем нажмите «Публично»."
                    )
                return
            if state == "unmanaged":
                raise RuntimeError(
                    "Порт занят процессом без подключения к панели. Он не был остановлен. Выберите другой порт или штатно завершите тот процесс."
                )
            settings, _, _, _ = self.profile()
            checked_directory(settings.directory)
            log = settings.directory / ".server" / "service.log"
            environment = dict(os.environ)
            environment["PYTHONUTF8"] = "1"
            kwargs = {"stdin": subprocess.DEVNULL, "close_fds": True, "env": environment}
            if os.name == "nt":
                kwargs["creationflags"] = (
                    subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                )
            else:
                kwargs["start_new_session"] = True
            with log.open("ab", buffering=0) as stream:
                program = sys.executable
                if getattr(sys, "frozen", False):
                    from .deployment import executable, installation_root, read_pointer

                    installed = installation_root()
                    if installed:
                        program = str(executable(installed, read_pointer(installed)))
                process = subprocess.Popen(
                    [program]
                    + ([] if getattr(sys, "frozen", False) else ["-m", "fresh_storage"])
                    + [
                        "--config",
                        str(self.config),
                        "--managed",
                    ]
                    + (["--publish-free"] if public else ["--publish-zrok"] if use_zrok else []),
                    # zrok2 is also selected automatically from saved settings.
                    stdout=stream,
                    stderr=stream,
                    **kwargs,
                )
            deadline = time.monotonic() + (90 if (public or use_zrok) else 12)
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("Сервер не запустился. Причина записана в журнале.")
                try:
                    status = self.request("/status")
                    if status["state"] == "running" and (
                        not (public or use_zrok)
                        or (status.get("public_tunnel") or {}).get("status") == "verified"
                    ):
                        self.event("Фоновый сервер запущен.")
                        return
                except (OSError, ValueError, ConnectionError):
                    pass
                time.sleep(0.1)
            raise RuntimeError(
                "Сервер ещё запускается. Проверьте состояние и журнал; второй процесс не запускался."
            )

    def stop(self):
        self.request("/stop", {})

    def configure_zrok(self, action, **values):
        with self.launch_guard():
            if self.snapshot()["state"] in {"running", "starting", "stopping"}:
                raise ValueError("Остановите сервер перед настройкой zrok2")
            settings, *_ = self.profile()
            config = ZrokConfig(settings.directory)
            if action == "install":
                config.install()
            elif action == "enable":
                config.enable(values["token"])
            elif action == "save":
                config.save(**values)
            elif action == "reserve":
                config.reserve()
            else:
                raise ValueError("Неизвестная настройка zrok2")
            self.event("Настройки zrok2 обновлены: " + action)
        self.event("Запрошена штатная остановка сервера; текущие запросы завершаются.")

    def network_account(self):
        from .network_client import NetworkClient

        try:
            return NetworkClient(self.profile()[0].directory).snapshot()
        except (OSError, ValueError):
            return {"status": "error"}

    def pair_network(self, descriptor=None):
        with self.launch_guard():
            return self._pair_network(descriptor)

    def _pair_network(self, descriptor=None):
        from .network_client import NetworkClient

        settings, _, port, _ = self.profile()
        client = NetworkClient(settings.directory)
        if self.snapshot()["state"] != "stopped":
            raise ValueError("Остановите сервер перед привязкой к общей сети")
        if descriptor:
            client.configure(json.loads(Path(descriptor).read_text(encoding="utf-8-sig")))
        return client.pair(port, settings.name)

    def finish_network(self):
        with self.launch_guard():
            return self._finish_network()

    def _finish_network(self):
        from .network_client import NetworkClient

        settings, _, _, _ = self.profile()
        client = NetworkClient(settings.directory)
        if self.snapshot()["state"] != "stopped":
            raise ValueError("Остановите сервер перед завершением привязки")
        if not client.poll():
            raise ValueError("Подтвердите код в кабинете и повторите проверку")
        client.apply(ZrokConfig(settings.directory))

    def user_access(self, ident, enabled):
        self.request("/user", {"id": ident, "enabled": enabled})
        self.event("Изменён доступ пользователя. При отключении сеансы и ссылки отозваны.")

    def storage(self, path, remove=False):
        change_storage(self.config, Path(path), remove)
        self.event("Обновлён список каталогов хранения.")

    def save_mesh(self, enabled, rate_mib, daily_gib):
        settings, *_ = self.profile()
        mesh_path = (
            settings.mesh_config or settings.directory / ".server" / "network" / "network.json"
        )
        if (
            type(enabled) is not bool
            or type(rate_mib) is not int
            or not 1 <= rate_mib <= 1024
            or type(daily_gib) is not int
            or not 0 <= daily_gib <= 1000000
        ):
            raise ValueError("Укажите скорость 1–1024 МиБ/с и неотрицательный дневной лимит ГиБ.")
        database = Database(settings.directory / ".server" / "storage.sqlite3")
        with VolumePool(settings.directory, settings.storage_directories, database).leases():
            value = json.loads(mesh_path.read_text(encoding="utf-8")) if mesh_path.exists() else {}
            value.update(
                help_network=enabled,
                relay_bytes_per_second=rate_mib * 1024**2,
                relay_daily_bytes=daily_gib * 1024**3,
            )
            atomic_json(mesh_path, value)
        self.event("Обновлены лимиты помощи общей сети.")

    def save_access(
        self, origin, signup, quota_gb, mail_config=None, port=None, access_mode="open"
    ):
        settings, _, old_port, _ = self.profile()
        if port is not None:
            from .network_client import NetworkClient

            if port != old_port and NetworkClient(settings.directory).binding_path.exists():
                raise ValueError(
                    "Установка привязана к этому порту. Сначала перенесите привязку через кабинет"
                )
            if not 1 <= port <= 65535:
                raise ValueError("Укажите локальный порт от 1 до 65535.")
            parsed = urlsplit(origin)
            if (
                origin == settings.origin
                and parsed.hostname in {"127.0.0.1", "localhost"}
                and parsed.port == old_port
            ):
                origin = f"{parsed.scheme}://{parsed.hostname}:{port}"
        Settings(settings.directory, public_url=origin, access_mode=access_mode)
        if quota_gb is not None and quota_gb < 0:
            raise ValueError("Лимит должен быть неотрицательным.")
        pool = VolumePool(
            settings.directory,
            settings.storage_directories,
            Database(settings.directory / ".server" / "storage.sqlite3"),
        )
        with pool.leases():
            value = json.loads(self.config.read_text(encoding="utf-8"))
            value.update(
                public_url=origin,
                signup=signup,
                access_mode=access_mode,
                quota_bytes=quota_gb * 1024**3 if quota_gb is not None else None,
            )
            if mail_config is not None:
                if mail_config.strip():
                    path = path_from(mail_config.strip().strip('"'), self.config.parent)
                    if not path.is_file():
                        raise ValueError("Приватный файл почты не найден.")
                    value["mail_config"] = stored_path(path, self.config.parent)
                else:
                    value.pop("mail_config", None)
            if port is not None:
                value["port"] = port
            atomic_json(self.config, value)
        self.event("Сохранены адрес, регистрация и лимит аккаунтов.")

    def network_cached(self):
        try:
            return json.loads((self.panel / "network.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {
                "status": "unknown",
                "title": "Интернет ещё не проверен",
                "detail": "Откройте «Доступ» и запустите проверку сети.",
            }

    def diagnose(self):
        result = inspect_network()
        atomic_json(self.panel / "network.json", result)
        self.event("Проверка сети: " + result["title"])
        return result

    def journal(self):
        paths = [self.panel / "events.log"]
        if self.config.exists():
            settings, _, _, _ = self.profile()
            paths.append(settings.directory / ".server" / "service.log")
        lines = []
        for path in paths:
            try:
                with path.open("rb") as stream:
                    stream.seek(0, 2)
                    stream.seek(max(0, stream.tell() - 32768))
                    lines.extend(
                        stream.read().decode("utf-8", errors="replace").splitlines()[-100:]
                    )
            except OSError:
                pass
        return (
            "\n".join(re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line) for line in lines)
            or "Событий пока нет."
        )
