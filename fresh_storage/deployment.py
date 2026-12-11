"""Versioned program folders and an atomic launcher pointer, separate from data."""

import json
import os
import shutil
import stat
import sys
import uuid
import zipfile
from pathlib import Path, PurePosixPath

from .control import atomic_json
from .updates import PRODUCT, UpdateError, version_tuple


def read_pointer(root):
    root = Path(root).resolve()
    try:
        marker = root / ".installation.json"
        pointer = root / "current.json"
        if marker.stat().st_size > 4096 or pointer.stat().st_size > 4096:
            raise ValueError
        data = json.loads(marker.read_text(encoding="utf-8-sig"))
        active = json.loads(pointer.read_text(encoding="utf-8-sig"))
        if data != {"format": 1, "product": PRODUCT} or active["format"] != 1:
            raise ValueError
        version_tuple(active["version"])
        return active["version"]
    except (OSError, ValueError, KeyError, TypeError):
        raise UpdateError("Повреждены сведения об установленной программе") from None


def executable(root, version):
    version_tuple(version)
    root = Path(root).resolve()
    path = root / "versions" / version / "CloudStorage.exe"
    if path.resolve() != path or not path.is_file():
        raise UpdateError("Не найден исполняемый файл выбранной версии")
    return path


def installation_root(program=None):
    if program is None and not getattr(sys, "frozen", False):
        return None
    program = Path(program or sys.executable).resolve()
    if program.parent.parent.name != "versions":
        return None
    root = program.parent.parent.parent
    if not (root / ".installation.json").is_file():
        return None
    read_pointer(root)
    executable(root, program.parent.name)
    return root


def select_version(root, version):
    executable(root, version)
    atomic_json(Path(root) / "current.json", {"format": 1, "version": version})


def package_name(version):
    version_tuple(version)
    return f"CloudStorage-Update-{version}-windows-x64.zip"


def extract_package(root, version, archive, *, components=True):
    """Never extract over the old version. Reject links, traversal and ZIP bombs."""
    root = Path(root).resolve()
    versions = root / "versions"
    versions.mkdir(exist_ok=True)
    if versions.resolve() != versions:
        raise UpdateError("Каталог версий не должен быть ссылкой")
    stage = versions / (".install-" + uuid.uuid4().hex)
    stage.mkdir()
    try:
        with zipfile.ZipFile(archive) as source:
            entries = source.infolist()
            if not 1 <= len(entries) <= 12000:
                raise UpdateError("Недопустимый список файлов пакета")
            names, total = set(), 0
            for entry in entries:
                name = entry.filename.rstrip("/")
                path = PurePosixPath(name)
                if (not name or path.is_absolute() or "\\" in name
                        or any(part in {".", ".."} or part.endswith((".", " "))
                               or ":" in part or any(ord(char) < 32 for char in part)
                               or part.split(".")[0].upper() in {
                                   "CON", "PRN", "AUX", "NUL",
                                   *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10)),
                               } for part in path.parts)
                        or name != path.as_posix() or name.casefold() in names
                        or stat.S_ISLNK(entry.external_attr >> 16) or entry.flag_bits & 1
                        or name in {".installation.json", "current.json"}):
                    raise UpdateError("Недопустимый путь внутри пакета обновления")
                names.add(name.casefold())
                total += entry.file_size
            if total > 4 * 1024**3 or shutil.disk_usage(versions).free < total + 32 * 1024**2:
                raise UpdateError("Недостаточно места или превышен размер распакованного обновления")
            for entry in entries:
                relative = PurePosixPath(entry.filename)
                if not components and relative.parts[0].casefold() == "components":
                    continue
                target = stage.joinpath(*relative.parts)
                if entry.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.open(entry) as incoming, target.open("xb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing, 1024 * 1024)
                if target.stat().st_size != entry.file_size:
                    raise UpdateError("Не совпал размер распакованного файла")
        if not (stage / "CloudStorage.exe").is_file():
            raise UpdateError("В пакете нет программы Cloud Storage")
        target = versions / version
        if target.exists():
            if read_pointer(root) == version:
                raise UpdateError("Нельзя заменять файлы активной версии")
            target.rename(versions / (".previous-" + version + "-" + uuid.uuid4().hex))
        stage.rename(target)
        return executable(root, version)
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as error:
        if isinstance(error, UpdateError):
            raise
        raise UpdateError("Не удалось распаковать пакет обновления") from None
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def dispatch_launcher():
    """The stable root launcher delegates before importing the application."""
    if not getattr(sys, "frozen", False):
        return
    root = Path(sys.executable).resolve().parent
    if (root / ".installation.json").is_file():
        target = executable(root, read_pointer(root))
        os.execv(str(target), [str(target), *sys.argv[1:]])
