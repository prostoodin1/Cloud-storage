"""Optional free HTTPS relay. Data stays in the server's selected storage roots."""

import base64
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import urllib.request
from datetime import UTC, datetime

from . import __version__
from .database import Database
from .volumes import VolumePool

LOG = logging.getLogger("fresh_storage")
# Published at https://localhost.run/docs/security . Unknown keys fail closed.
HOST_FINGERPRINT = "SHA256:pG6qrBxubYfWa1Zadu/V0NUgjEDiBds/7e2xzte/QNM"
ADDRESS = re.compile(r"[a-z0-9-]+(?:\.app)?\.(?:lhr\.life|localhost\.run)", re.ASCII)


def fingerprint(key):
    return "SHA256:" + base64.b64encode(
        hashlib.sha256(base64.b64decode(key, validate=True)).digest()
    ).decode().rstrip("=")


def verified_host_lines(output):
    result = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "localhost.run" and parts[1] == "ssh-ed25519":
            try:
                if fingerprint(parts[2]) == HOST_FINGERPRINT:
                    result.append(line)
            except ValueError:
                pass
    if not result:
        raise RuntimeError(
            "SSH-ключ localhost.run не совпал с опубликованным. Подключение отклонено; проверку ключа не отключайте."
        )
    return result


def registered_address(line):
    try:
        value = json.loads(line)
    except ValueError:
        return None
    if not isinstance(value, dict) or value.get("type") != "run.localhost.tunnel.registered":
        return None
    data = value.get("data", {})
    address = data.get("address", "") if isinstance(data, dict) else ""
    if isinstance(address, str) and ADDRESS.fullmatch(address) and data.get("port") == 80:
        return "https://" + address
    return None


def invalidate_sessions(settings):
    database = Database(settings.directory / ".server" / "storage.sqlite3")
    with VolumePool(settings.directory, settings.storage_directories, database).leases():
        with database.transaction() as connection:
            connection.execute("DELETE FROM sessions")


class FreeTunnel:
    def __init__(self, state, port):
        ssh, keyscan = shutil.which("ssh"), shutil.which("ssh-keyscan")
        if not ssh or not keyscan:
            raise RuntimeError("Нужен установленный OpenSSH: ssh и ssh-keyscan.")
        self.process = None
        self.url = None
        self.status = "connecting"
        self.detail = "Подключаю бесплатный HTTPS-канал."
        self.changed = threading.Event()
        self.closed = threading.Event()
        self.events = queue.Queue()
        self.lock = threading.Lock()
        self.checked_at = None
        folder = state.resolve() / ".server"
        folder.mkdir(parents=True, exist_ok=True)
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        scan = subprocess.run(
            [keyscan, "-T", "8", "-t", "ed25519", "localhost.run"],
            capture_output=True,
            text=True,
            timeout=15,
            **kwargs,
        )
        lines = verified_host_lines(scan.stdout)
        known = folder / "tunnel-known-hosts"
        if known.is_symlink():
            raise RuntimeError("Недопустимый файл SSH-ключей сервера.")
        known.write_text("\n".join(lines) + "\n", encoding="ascii")
        arguments = [
            ssh,
            "-F",
            os.devnull,
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "PasswordAuthentication=no",
            "-o",
            "KbdInteractiveAuthentication=no",
            "-o",
            "PubkeyAuthentication=no",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "UserKnownHostsFile=tunnel-known-hosts",
            "-o",
            "HostKeyAlgorithms=ssh-ed25519",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            "-R",
            f"80:127.0.0.1:{port}",
            "nokey@localhost.run",
            "--",
            "--output",
            "json",
        ]
        self.process = subprocess.Popen(
            arguments,
            cwd=folder,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **kwargs,
        )
        self.reader = threading.Thread(target=self.read_events, daemon=True)
        self.reader.start()
        try:
            self.url = self.events.get(timeout=25)
            if not self.url:
                raise RuntimeError("SSH-посредник закрыл соединение. Публичный канал не открыт.")
        except BaseException as error:
            self.close()
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
            raise RuntimeError(
                "Не удалось получить бесплатный адрес localhost.run. Проверьте сеть и доступность посредника."
            ) from None
        self.status = "connected"
        self.detail = "SSH подключён. Проверяю публичный HTTPS после запуска сервера."
        LOG.info(
            "Временный публичный адрес: %s. Бесплатный адрес может смениться; канал общий.",
            self.url,
        )

    def read_events(self):
        first = None
        while not self.closed.is_set():
            line = self.process.stdout.readline(65537)
            if not line:
                break
            if len(line) > 65536:
                continue
            address = registered_address(line)
            if address:
                if first is None:
                    first = address
                    self.events.put(address)
                elif address != first:
                    self.changed.set()
        if first is None:
            self.events.put(None)

    def snapshot(self):
        with self.lock:
            return {
                "provider": "localhost.run",
                "url": self.url,
                "status": self.status,
                "detail": self.detail,
                "checked_at": self.checked_at,
                "temporary": True,
                "limits": "Адрес меняется; канал общий. Стабильность и безлимитная скорость не гарантируются.",
            }

    def watch(self, server):
        def monitor():
            attempted = False
            while not self.closed.wait(0.5):
                if server.should_exit:
                    return
                if self.changed.is_set() or self.process.poll() is not None:
                    with self.lock:
                        self.status = "disconnected"
                        self.detail = "Бесплатный адрес сменился или SSH-соединение закрыто. Публикация остановлена; её можно запустить заново."
                    LOG.warning(self.detail)
                    server.should_exit = True
                    return
                if server.started and not attempted:
                    attempted = True
                    for _ in range(3):
                        try:
                            with urllib.request.urlopen(
                                self.url + "/health", timeout=8
                            ) as response:
                                value = json.loads(response.read(4096))
                            if value.get("status") == "ok" and value.get("version") == __version__:
                                with self.lock:
                                    self.status = "verified"
                                    self.detail = "Публичный HTTPS ответил через посредника. Проверка с отдельного телефона не выполнялась автоматически."
                                    self.checked_at = datetime.now(UTC).isoformat()
                                LOG.info("HTTPS через бесплатный SSH-посредник проверен.")
                                break
                        except Exception:
                            if self.closed.wait(1):
                                return

        self.monitor = threading.Thread(target=monitor, daemon=True)
        self.monitor.start()

    def close(self):
        self.closed.set()
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        if self.process and self.process.stdout:
            self.process.stdout.close()
