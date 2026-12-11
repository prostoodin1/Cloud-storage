"""Signed update discovery and streaming downloads; never modifies a running install."""

import base64
import hashlib
import json
import os
import re
import shutil
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import __version__
from .control import atomic_json

PRODUCT = "cloud-storage-fresh"
MAX_MANIFEST = 256 * 1024
MAX_FILE = 8 * 1024**3
BUILTIN_CHANNEL = Path(__file__).with_name("update-channel.json")


class UpdateError(RuntimeError):
    pass


class UpdateCancelled(UpdateError):
    pass


def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,5}\.\d{1,5}\.\d{1,5}", value):
        raise UpdateError("Некорректная версия обновления")
    return tuple(map(int, value.split(".")))


def valid_url(url, allow_local_http=False):
    try:
        parsed = urlsplit(url)
        local = allow_local_http and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
        if (
            parsed.scheme != "https" and not (local and parsed.scheme == "http")
        ) or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError
        if parsed.port == 0:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise UpdateError("Источник обновления должен использовать HTTPS") from None
    return url


class SecureRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_local_http=False):
        self.allow_local_http = allow_local_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        valid_url(newurl, self.allow_local_http)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass(frozen=True)
class UpdateFile:
    name: str
    url: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Release:
    version: str
    files: tuple[UpdateFile, ...]
    envelope: bytes


class UpdateClient:
    def __init__(self, url, public_key, cache, *, current=__version__, allow_local_http=False):
        self.allow_local_http = allow_local_http
        self.url = valid_url(url, allow_local_http)
        try:
            self.key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
        except (ValueError, TypeError):
            raise UpdateError("Некорректный ключ проверки обновлений") from None
        self.current = current
        self.cache = Path(cache)
        self.opener = urllib.request.build_opener(SecureRedirect(allow_local_http))

    @classmethod
    def from_config(cls, config):
        profile = Path(config).resolve().parent
        path = profile / "update-source.json"
        if not path.exists():
            path = BUILTIN_CHANNEL
        if not path.exists():
            return None
        try:
            if path.stat().st_size > 8192:
                raise ValueError
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return cls(data["manifest_url"], data["public_key"], profile / ".updates")
        except (OSError, ValueError, TypeError, KeyError):
            raise UpdateError("Не удалось прочитать update-source.json") from None

    def open(self, url):
        valid_url(url, self.allow_local_http)
        request = urllib.request.Request(url, headers={
            "User-Agent": f"CloudStorage/{self.current}", "Accept-Encoding": "identity",
        })
        return self.opener.open(request, timeout=8)

    def parse(self, envelope):
        try:
            if len(envelope) > MAX_MANIFEST:
                raise ValueError
            signed = json.loads(envelope)
            payload = base64.b64decode(signed["payload"], validate=True)
            self.key.verify(base64.b64decode(signed["signature"], validate=True), payload)
            data = json.loads(payload)
            if data["schema"] != 1 or data["product"] != PRODUCT or data["channel"] != "stable":
                raise ValueError
            version_tuple(data["version"])
            if not isinstance(data["files"], list) or not 1 <= len(data["files"]) <= 32:
                raise ValueError
            files, names = [], set()
            for entry in data["files"]:
                name = entry["name"]
                if (
                    not isinstance(name, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", name)
                    or name.endswith(".")
                    or name.split(".")[0].upper() in {
                        "CON", "PRN", "AUX", "NUL",
                        *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10)),
                    }
                    or name.lower() in names
                    or name.lower() == "manifest.json"
                    or type(entry["size"]) is not int
                    or not 0 <= entry["size"] <= MAX_FILE
                    or not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"])
                ):
                    raise ValueError
                names.add(name.lower())
                files.append(UpdateFile(
                    name, valid_url(entry["url"], self.allow_local_http),
                    entry["size"], entry["sha256"],
                ))
            return Release(data["version"], tuple(files), envelope)
        except (ValueError, TypeError, KeyError, InvalidSignature):
            raise UpdateError("Подпись или содержимое списка обновлений не прошли проверку") from None

    def check(self):
        try:
            with self.open(self.url) as response:
                if response.status != 200:
                    raise UpdateError("Сервис обновлений вернул ошибку")
                envelope = response.read(MAX_MANIFEST + 1)
            release = self.parse(envelope)
            return release if version_tuple(release.version) > version_tuple(self.current) else None
        except UpdateError:
            raise
        except (OSError, ValueError):
            raise UpdateError("Сервис обновлений недоступен. Сервер продолжает работать.") from None

    def download(self, release, progress, cancel=None):
        """Publish a ready directory only after every signed size and digest matches."""
        cancel = cancel or threading.Event()
        # Revalidate the release even when supplied by a caller rather than check().
        if self.parse(release.envelope) != release:
            raise UpdateError("Список файлов изменился после проверки")
        if version_tuple(release.version) <= version_tuple(self.current):
            raise UpdateError("Эта версия уже установлена")
        ready = self.find_ready(release)
        if ready is not None:
            for item in release.files:
                if cancel.is_set():
                    raise UpdateCancelled("Загрузка отменена")
                progress(item, "complete", item.size, 0)
            return ready
        self.cache.mkdir(parents=True, exist_ok=True)
        required = sum(item.size for item in release.files) + 16 * 1024**2
        if shutil.disk_usage(self.cache).free < required:
            raise UpdateError("Недостаточно места для загрузки обновления")
        stage = self.cache / ("download-" + uuid.uuid4().hex)
        stage.mkdir()
        try:
            for item in release.files:
                received, started = 0, time.monotonic()
                digest = hashlib.sha256()
                progress(item, "downloading", 0, 0)
                try:
                    with self.open(item.url) as response, (stage / item.name).open("xb") as output:
                        if response.status != 200:
                            raise UpdateError("Не удалось получить файл обновления")
                        while True:
                            if cancel.is_set():
                                raise UpdateCancelled("Загрузка отменена")
                            block = response.read(64 * 1024)
                            if not block:
                                break
                            received += len(block)
                            if received > item.size:
                                raise UpdateError("Размер файла отличается от подписанного списка")
                            output.write(block)
                            digest.update(block)
                            progress(item, "downloading", received, received / max(0.001, time.monotonic() - started))
                        output.flush()
                        os.fsync(output.fileno())
                    progress(item, "verifying", received, 0)
                    if received != item.size or digest.hexdigest() != item.sha256:
                        raise UpdateError("Файл повреждён: размер или SHA-256 не совпадает")
                    progress(item, "complete", received, 0)
                except Exception:
                    progress(item, "cancelled" if cancel.is_set() else "failed", received, 0)
                    raise
            if cancel.is_set():
                raise UpdateCancelled("Загрузка отменена")
            (stage / "manifest.json").write_bytes(release.envelope)
            ready = self.cache / (release.version + "-" + uuid.uuid4().hex)
            stage.rename(ready)
            atomic_json(self.cache / "ready.json", {"version": release.version, "directory": ready.name})
            return ready
        except UpdateError:
            raise
        except (OSError, ValueError):
            raise UpdateError("Загрузка прервана. Рабочая версия не изменена; можно повторить.") from None
        finally:
            if stage.exists():
                shutil.rmtree(stage)

    def verify_download(self, release, directory):
        """Recheck signatures and actual cached bytes immediately before any apply."""
        if self.parse(release.envelope) != release:
            raise UpdateError("Список файлов изменился после проверки")
        directory = Path(directory)
        try:
            if directory.is_symlink() or directory.resolve().parent != self.cache.resolve():
                raise UpdateError("Файлы обновления находятся вне кэша этой установки")
            manifest = directory / "manifest.json"
            if manifest.stat().st_size > MAX_MANIFEST or manifest.read_bytes() != release.envelope:
                raise UpdateError("Сохранённый список обновления изменился")
            for item in release.files:
                path = directory / item.name
                if path.is_symlink() or path.resolve().parent != directory.resolve():
                    raise UpdateError("Недопустимый путь файла обновления")
                if path.stat().st_size != item.size:
                    raise UpdateError("Файл обновления изменился после загрузки")
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    while block := stream.read(1024 * 1024):
                        digest.update(block)
                if digest.hexdigest() != item.sha256:
                    raise UpdateError("Файл обновления изменился после загрузки")
            return directory
        except (OSError, ValueError):
            raise UpdateError("Не удалось подтвердить готовность скачанного обновления") from None

    def find_ready(self, release):
        try:
            pointer = self.cache / "ready.json"
            if pointer.stat().st_size > 8192:
                return None
            ready = json.loads(pointer.read_text())
            name = ready["directory"]
            if (ready["version"] != release.version or not isinstance(name, str)
                    or not re.fullmatch(re.escape(release.version) + r"-[a-f0-9]{32}", name)):
                return None
            return self.verify_download(release, self.cache / name)
        except (OSError, ValueError, KeyError, TypeError, UpdateError):
            return None
