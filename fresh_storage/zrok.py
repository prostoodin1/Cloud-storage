"""Managed zrok2 public HTTP adapter. Never publish storage folders or control ports."""

import hashlib
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import urllib.request
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .control import atomic_json

VERSION = "2.0.12"
ARCHIVE_SHA = "139eb5c3cdadb960fedd45210ce87d7f9cdd60c325a2ce6e253b2e1231d8ab83"
BINARY_SHA = "7f1fe34a763038d9aa38cd495410ab628b31400959e0a17c1583ae00b035989d"
DOWNLOAD = f"https://github.com/openziti/zrok/releases/download/v{VERSION}/zrok_{VERSION}_windows_amd64.tar.gz"
API = "https://api-v2.zrok.io"
NAME = re.compile(r"[a-z][a-z0-9-]{2,62}", re.ASCII)
NAMESPACE = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
URL = re.compile(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?/?")


def endpoint_message(line):
    try:
        value = json.loads(line)
        if isinstance(value, dict):
            line = value.get("msg", "")
    except ValueError:
        pass
    if not isinstance(line, str) or "access your zrok share at" not in line:
        return None
    tail = line.split("endpoints:", 1)[-1].strip()
    match = URL.search(tail)
    if match:
        return origin(match.group())
    # v2.0.12 emits JSON with a bare namespace hostname, without https://.
    for candidate in tail.split():
        if re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+(?:\:[0-9]+)?", candidate):
            return origin("https://" + candidate)
    return None


def hidden():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def origin(value):
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Укажите HTTPS-адрес API без пути, пароля и параметров")
    return value.rstrip("/")


class ZrokConfig:
    def __init__(self, state):
        self.state = Path(state).resolve()
        self.folder = self.state / ".server" / "zrok2"
        self.path = self.folder / "settings.json"
        self.binary = self.folder / VERSION / "zrok2.exe"

    def read(self):
        instance = self.state / ".server" / "instance.id"
        ident = (
            instance.read_text().strip()[:12]
            if instance.exists()
            else hashlib.sha256(str(self.state).encode()).hexdigest()[:12]
        )
        value = {
            "enabled": False,
            "api": API,
            "namespace": "public",
            "name": "cloud-storage-" + ident,
        }
        if self.path.exists():
            value.update(json.loads(self.path.read_text(encoding="utf-8")))
        if (
            type(value["enabled"]) is not bool
            or not NAME.fullmatch(value["name"])
            or not NAMESPACE.fullmatch(value["namespace"])
        ):
            raise ValueError("Имя: 3–63 строчные латинские буквы, цифры и дефис; первая — буква")
        value["api"] = origin(value["api"])
        return value

    def save(self, enabled, api, namespace, name):
        from .network_client import NetworkClient

        network = NetworkClient(self.state)
        if network.binding_path.exists():
            bound = network.binding()
            if (api, namespace, name) != (bound["api"], bound["namespace"], bound["name"]):
                raise ValueError("Адрес этой установки управляется через кабинет Cloud Storage")
        value = {"enabled": enabled, "api": origin(api), "namespace": namespace, "name": name}
        if (
            type(enabled) is not bool
            or not NAME.fullmatch(name)
            or not NAMESPACE.fullmatch(namespace)
        ):
            raise ValueError(
                "Проверьте имя адреса и пространство имён: используйте латинские буквы, цифры и дефис"
            )
        atomic_json(self.path, value)

    def cleanup_previous(self):
        active = self.folder / "active.json"
        if not active.exists():
            return
        value = json.loads(active.read_text())
        pid = value.get("pid")
        if type(pid) is int and os.name == "nt":
            import ctypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.restype = ctypes.c_void_p
            handle = kernel.OpenProcess(0x1000, False, pid)
            if handle:
                kernel.CloseHandle.argtypes = [ctypes.c_void_p]
                kernel.CloseHandle(handle)
                raise ValueError("Предыдущий туннель ещё работает. Остановите его через панель")
        token = value.get("token", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token):
            raise ValueError("Повреждены сведения о туннеле zrok2")
        # Delete only the exact share created by this installation, never a name.
        rows = self.names()
        if any(n.get("shareToken") == token for n in rows):
            self.run(["delete", "share", token])
        active.unlink(missing_ok=True)

    def env(self, profile=None):
        result = dict(os.environ)
        value = self.read()
        result["ZROK2_API_ENDPOINT"] = value["api"]
        if profile is not None or (value["api"] != API and os.name == "nt"):
            profile = profile or self.profile_root()
            profile.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Go's Windows UserHomeDir uses USERPROFILE. Only this child gets it;
            # the user's existing cloud environment remains untouched.
            result["USERPROFILE"] = str(profile)
            result["HOME"] = str(profile)
        return result

    def profile_root(self):
        api = self.read()["api"]
        if api == API:
            return Path.home()
        return self.folder / "profiles" / hashlib.sha256(api.encode()).hexdigest()[:16]

    def installed(self):
        return self.binary.is_file()

    def verify_binary(self):
        if (
            not self.installed()
            or hashlib.sha256(self.binary.read_bytes()).hexdigest() != BINARY_SHA
        ):
            raise ValueError(
                "zrok2 отсутствует или контрольная сумма не совпала. Нажмите «Установить zrok2»"
            )

    def install(self):
        if os.name != "nt" or platform.machine().lower() not in {"amd64", "x86_64"}:
            raise ValueError("Встроенная установка zrok2 пока поддерживает Windows x64")
        self.binary.parent.mkdir(parents=True, exist_ok=True)
        cached = Path(__file__).resolve().parents[1] / ".tools" / "zrok2" / VERSION / "zrok2.exe"
        if getattr(sys, "frozen", False):
            cached = Path(sys.executable).parent / "components" / "zrok2.exe"
        if cached.is_file() and hashlib.sha256(cached.read_bytes()).hexdigest() == BINARY_SHA:
            data = cached.read_bytes()
        else:
            archive = self.binary.with_suffix(".download")
            try:
                with (
                    urllib.request.urlopen(DOWNLOAD, timeout=45) as response,
                    archive.open("wb") as stream,
                ):
                    total = 0
                    while block := response.read(1024**2):
                        total += len(block)
                        if total > 128 * 1024**2:
                            raise ValueError("Превышен размер пакета zrok2")
                        stream.write(block)
                if hashlib.sha256(archive.read_bytes()).hexdigest() != ARCHIVE_SHA:
                    raise ValueError("Контрольная сумма загрузки zrok2 не совпала")
                with tarfile.open(archive) as tar:
                    member = next(
                        m
                        for m in tar.getmembers()
                        if m.isfile() and Path(m.name).name == "zrok2.exe"
                    )
                    if member.size > 256 * 1024**2:
                        raise ValueError("Недопустимый размер zrok2")
                    data = tar.extractfile(member).read()
            finally:
                archive.unlink(missing_ok=True)
        if hashlib.sha256(data).hexdigest() != BINARY_SHA:
            raise ValueError("Контрольная сумма zrok2 не совпала")
        temporary = self.binary.with_suffix(".tmp")
        temporary.write_bytes(data)
        os.replace(temporary, self.binary)
        shutil.copyfile(
            Path(__file__).with_name("zrok-LICENSE.txt"), self.binary.parent / "LICENSE.txt"
        )
        self.verify_binary()

    def run(self, args, timeout=35):
        self.verify_binary()
        from .network_client import NetworkClient

        network = NetworkClient(self.state)
        context = network.native_profile() if network.binding_path.exists() else nullcontext(None)
        try:
            with context as profile:
                result = subprocess.run(
                    [str(self.binary), *args],
                    env=self.env(profile),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    **hidden(),
                )
        except subprocess.TimeoutExpired:
            raise RuntimeError("zrok2 не ответил вовремя. Проверьте сеть и аккаунт") from None
        if result.returncode:
            # Never include argv/stdout: enable accepts a secret account token.
            raise RuntimeError(
                "zrok2 отклонил запрос. Проверьте аккаунт, доступность API, лимиты и занятость имени"
            )
        return result.stdout

    def enabled_environment(self):
        # Inspect only existence, never expose the account token or identity.
        from .network_client import NetworkClient

        network = NetworkClient(self.state)
        if network.binding_path.exists():
            return network.profile_path.exists()
        return (self.profile_root() / ".zrok2" / "environment.json").is_file()

    def enable(self, token):
        if self.enabled_environment():
            if token.strip():
                raise ValueError("zrok2 уже подключён на этом компьютере. Оставьте токен пустым")
            self.run(["status"])
            return
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,256}", token):
            raise ValueError("Вставьте токен аккаунта zrok2 в скрытое поле")
        self.run(["enable", "--headless", "--description", "Cloud Storage", "--", token])

    def names(self):
        return json.loads(self.run(["list", "names", "--json"], timeout=10))

    def reserve(self):
        value = self.read()
        matches = [
            n
            for n in self.names()
            if n["name"] == value["name"] and n["namespaceToken"] == value["namespace"]
        ]
        if not matches:
            self.run(["create", "name", "-n", value["namespace"], value["name"]])
        elif not matches[0].get("reserved"):
            self.run(["modify", "name", "-n", value["namespace"], value["name"], "-r"])
        if any(n.get("shareToken") for n in matches):
            raise ValueError(
                "Это имя уже используется работающим туннелем. Выберите другое или остановите его"
            )

    def snapshot(self):
        return self.read() | {
            "installed": self.installed(),
            "account_ready": self.enabled_environment(),
            "version": VERSION,
            "service_kind": "cloud" if self.read()["api"] == API else "self-hosted",
        }


class ZrokTunnel:
    temporary = False
    upload_chunk_bytes = 1024**2

    def __init__(self, state, port):
        self.config = ZrokConfig(state)
        self.config.verify_binary()
        if not self.config.enabled_environment():
            raise ValueError("Подключите аккаунт во вкладке zrok2")
        self.config.cleanup_previous()
        self.config.reserve()
        self.port, self.url, self.process = port, None, None
        self.status, self.detail = "connecting", "Подключаю постоянный адрес zrok2"
        self.checked_at, self.share_token = None, None
        self.closed = threading.Event()
        self.lock = threading.RLock()
        self.events = queue.Queue()
        try:
            self._launch()
            self.url = self.events.get(timeout=45)
            if not self.url:
                raise RuntimeError("zrok2 не выдал публичный адрес")
            self._capture_share()
            self.status = "connected"
        except BaseException as error:
            if not self.share_token:
                try:
                    self._capture_share()
                except (OSError, RuntimeError, ValueError):
                    pass
            self.close()
            if isinstance(error, queue.Empty):
                raise RuntimeError(
                    "zrok2 не выдал адрес за 45 секунд. Проверьте сеть и аккаунт"
                ) from None
            raise

    def _launch(self):
        value = self.config.read()
        from .network_client import NetworkClient

        network = NetworkClient(self.config.state)
        self.profile_context = (
            network.native_profile() if network.binding_path.exists() else nullcontext(None)
        )
        profile = self.profile_context.__enter__()
        self.process = subprocess.Popen(
            [
                str(self.config.binary),
                "share",
                "public",
                "--headless",
                "--force-local",
                "--backend-mode",
                "proxy",
                "-n",
                value["namespace"] + ":" + value["name"],
                f"http://127.0.0.1:{self.port}",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.config.env(profile),
            **hidden(),
        )
        process = self.process

        def read():
            found = False
            for line in iter(lambda: process.stdout.readline(65537), ""):
                if len(line) > 65536:
                    continue
                address = endpoint_message(line)
                if address:
                    self.events.put(address)
                    found = False
                    continue
                # Legacy plain output can put the URL on the next line.
                if "access your zrok share at" in line:
                    found = True
                if found:
                    match = URL.search(line)
                    if match:
                        self.events.put(origin(match.group()))
                        found = False
            self.events.put(None)

        threading.Thread(target=read, daemon=True).start()

    def _capture_share(self):
        value = self.config.read()
        rows = [
            n
            for n in self.config.names()
            if n["name"] == value["name"] and n["namespaceToken"] == value["namespace"]
        ]
        if len(rows) != 1 or not rows[0].get("shareToken"):
            raise RuntimeError("Не удалось подтвердить созданный туннель zrok2")
        self.share_token = rows[0]["shareToken"]
        atomic_json(
            self.config.folder / "active.json",
            {"token": self.share_token, "url": self.url, "pid": self.process.pid},
        )

    def _stop_process(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=4)
        if self.process and self.process.stdout:
            self.process.stdout.close()
        if getattr(self, "profile_context", None):
            self.profile_context.__exit__(None, None, None)
            self.profile_context = None
        if self.share_token:
            try:
                self.config.run(["delete", "share", self.share_token], timeout=15)
                self.share_token = None
                (self.config.folder / "active.json").unlink(missing_ok=True)
            except (OSError, RuntimeError):
                pass  # Keep the exact token for safe cleanup on the next launch.

    def snapshot(self):
        with self.lock:
            return {
                "provider": "zrok2",
                "url": self.url,
                "status": self.status,
                "detail": self.detail,
                "checked_at": self.checked_at,
                "temporary": False,
                "limits": (
                    "Облачный бесплатный zrok: 5 ГБ/сутки. HTTPS завершается у публичного посредника."
                    if self.config.read()["api"] == API
                    else "Свой сервис zrok2: ограничения задаёт владелец, тариф myzrok.io не используется. HTTPS завершается у вашего шлюза."
                ),
            }

    def watch(self, server):
        def monitor():
            while not self.closed.wait(2):
                if server.should_exit:
                    return
                if self.process.poll() is not None:
                    with self.lock:
                        self.status, self.detail = (
                            "reconnecting",
                            "zrok2 отключён; восстанавливаю прежний адрес",
                        )
                    self._stop_process()
                    if self.closed.wait(5):
                        return
                    self.events = queue.Queue()
                    try:
                        self._launch()
                        address = self.events.get(timeout=45)
                        if address != self.url:
                            raise RuntimeError("Публичный адрес изменился")
                        self._capture_share()
                    except (OSError, RuntimeError, queue.Empty):
                        self._stop_process()
                        continue
                if server.started:
                    try:
                        request = urllib.request.Request(
                            self.url + "/health", headers={"skip_zrok_interstitial": "true"}
                        )
                        with urllib.request.urlopen(request, timeout=8) as response:
                            value = json.loads(response.read(4096))
                        if value.get("status") == "ok" and value.get("version") == __version__:
                            with self.lock:
                                self.status, self.detail = (
                                    "verified",
                                    "zrok2: публичный HTTPS проверен. Файлы остаются на ваших дисках",
                                )
                                self.checked_at = datetime.now(UTC).isoformat()
                        else:
                            raise ValueError("Unexpected health response")
                    except Exception:
                        with self.lock:
                            self.status, self.detail = (
                                "unverified",
                                "zrok2 запущен, но публичный ответ пока не подтверждён: проверьте сеть и лимит аккаунта",
                            )
                self.closed.wait(13)

        self.monitor = threading.Thread(target=monitor, daemon=True)
        self.monitor.start()

    def close(self):
        self.closed.set()
        monitor = getattr(self, "monitor", None)
        if monitor and monitor is not threading.current_thread():
            self.events.put(None)
            monitor.join(timeout=20)
        self._stop_process()
