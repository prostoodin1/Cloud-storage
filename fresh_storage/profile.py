import json
import os
import shutil
import uuid
from pathlib import Path

from .database import Database
from .settings import Settings
from .volumes import VolumePool, prepare_volume, read_marker


def path_from(value, base):
    path = Path(value).expanduser()
    return (base / path).resolve() if not path.is_absolute() else path.resolve()


def stored_path(path, base):
    try:
        return os.path.relpath(path, base)
    except ValueError:  # Different Windows drives.
        return str(path)


def load_profile(path):
    path = path.resolve()
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict) or value.get("format") != 1:
        raise ValueError("Unsupported server configuration")
    if not isinstance(value.get("storage"), list) or not value["storage"]:
        raise ValueError("Choose at least one storage folder")
    state = path_from(value["state"], path.parent)
    volumes = tuple(path_from(item, path.parent) for item in value["storage"])
    settings = Settings(
        state,
        public_url=value["public_url"],
        name=value.get("name", "Cloud Storage"),
        signup=value.get("signup", True),
        access_mode=value.get("access_mode", "open"),
        quota_bytes=value.get("quota_bytes"),
        storage_directories=volumes,
        mesh_config=path_from(value["mesh_config"], path.parent)
        if value.get("mesh_config")
        else None,
        mesh_network=path_from(value["mesh_network"], path.parent)
        if value.get("mesh_network")
        else None,
    )
    port = value.get("port", 8800)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("Invalid listener port")
    return (
        settings,
        value.get("host", "127.0.0.1"),
        port,
        path_from(value["mail_config"], path.parent) if value.get("mail_config") else None,
    )


def available_disks():
    roots = (
        [Path(f"{letter}:/") for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
        if os.name == "nt"
        else [Path("/")]
    )
    result = []
    for root in roots:
        try:
            if root.is_dir():
                usage = shutil.disk_usage(root)
                result.append((root, usage.free, usage.total))
        except OSError:
            pass
    return result


def configure(path, mail_config=None):
    path = path.resolve()
    if path.exists():
        raise ValueError("Configuration already exists; it will not be overwritten")
    print("Cloud Storage — настройка своего сервера")
    print("Выбираются папки для файлов. Форматирование дисков не выполняется.")
    for root, free, total in available_disks():
        print(f"  {root}  свободно {free / 1024**3:.1f} ГиБ из {total / 1024**3:.1f} ГиБ")
    name = input("Название сервера [Cloud Storage]: ").strip() or "Cloud Storage"
    state = path_from(
        input("Папка аккаунтов и настроек [server-state]: ").strip() or "server-state", path.parent
    )
    chosen = []
    while True:
        value = (
            input("Папка для файлов на выбранном диске (Enter — закончить): ").strip().strip('"')
        )
        if not value:
            if chosen:
                break
            print(
                "Укажите хотя бы одну папку, например D:\\CloudStorage или /mnt/data/cloud-storage."
            )
            continue
        root = path_from(value, path.parent)
        if root == Path(root.anchor):
            print("Выберите отдельную папку на диске, например D:\\CloudStorage.")
            continue
        if any(
            root == old or root.is_relative_to(old) or old.is_relative_to(root)
            for old in [*chosen, state]
        ):
            print(
                "Папки файлов должны быть отдельными и не находиться внутри папки настроек или друг друга."
            )
            continue
        chosen.append(root)
    port = int(input("Локальный порт сервера [8800]: ").strip() or "8800")
    if not 1 <= port <= 65535:
        raise ValueError("Invalid port")
    origin = (
        input(f"Публичный HTTPS-адрес (Enter — пока http://127.0.0.1:{port}): ").strip()
        or f"http://127.0.0.1:{port}"
    )
    Settings(state, public_url=origin)
    mail = (
        input(
            "Файл настроек SMTP ["
            + (str(mail_config) if mail_config else "Enter — SMTP_* из окружения")
            + "]: "
        )
        .strip()
        .strip('"')
    ) or (str(mail_config) if mail_config else "")
    value = {
        "format": 1,
        "name": name,
        "state": stored_path(state, path.parent),
        "storage": [stored_path(root, path.parent) for root in chosen],
        "host": "127.0.0.1",
        "port": port,
        "public_url": origin,
        "signup": True,
    }
    if mail:
        value["mail_config"] = stored_path(path_from(mail, path.parent), path.parent)
    print("Будут использованы папки:")
    print("  Настройки: " + str(state))
    for root in chosen:
        print("  Файлы: " + str(root))
    if input("Создать эту конфигурацию? [да/нет]: ").strip().lower() not in {"да", "yes", "y"}:
        print("Настройка отменена. Каталоги хранения не создавались.")
        return
    for root in chosen:
        prepare_volume(state, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
    print(f'Сохранено: {path}\nЗапуск: python -m fresh_storage --config "{path}"')
    print(
        "Публичный адрес заработает после настройки DNS, HTTPS и внешнего доступа. Настройка не открывает порты автоматически."
    )


def change_storage(config, folder, remove=False):
    config = config.resolve()
    settings, _, _, _ = load_profile(config)
    root = path_from(str(folder), config.parent)
    roots = list(settings.storage_directories)
    db = Database(settings.directory / ".server" / "storage.sqlite3")
    pool = VolumePool(settings.directory, tuple(roots), db)
    with pool.leases():
        return _change_storage_locked(config, root, roots, db, pool, settings, remove)


def _change_storage_locked(config, root, roots, db, pool, settings, remove):
    if remove:
        if root not in roots or len(roots) == 1:
            raise ValueError("Keep at least one configured storage folder")
        ident = read_marker(root, pool.owner)
        with db.connect() as connection:
            used = connection.execute(
                "SELECT 1 FROM entries WHERE kind='file' AND volume=? UNION SELECT 1 FROM uploads WHERE state='uploading' AND volume=? UNION SELECT 1 FROM garbage WHERE volume=? LIMIT 1",
                (ident, ident, ident),
            ).fetchone()
        if used:
            raise ValueError(
                "This storage still contains files or unfinished work; it cannot be removed"
            )
        roots.remove(root)
    else:
        if (
            root == settings.directory
            or root.is_relative_to(settings.directory)
            or settings.directory.is_relative_to(root)
            or any(root.is_relative_to(old) or old.is_relative_to(root) for old in roots)
        ):
            raise ValueError("Choose a separate new storage folder")
        prepare_volume(settings.directory, root)
        roots.append(root)
        VolumePool(settings.directory, tuple(roots), db)
    value = json.loads(config.read_text(encoding="utf-8-sig"))
    value["storage"] = [stored_path(item, config.parent) for item in roots]
    temporary = config.with_name(config.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, config)
    finally:
        temporary.unlink(missing_ok=True)
    print(
        "Список дисков сохранён. Перезапустите сервер для применения. Уже загруженные файлы не перемещались."
    )
