import json
import re
import shutil
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from fastapi import HTTPException

from .storage import checked_directory, storage_lease


class VolumeError(RuntimeError):
    pass


def identifier(path):
    if path.is_symlink():
        raise RuntimeError("Storage identifier cannot be a symbolic link")
    value = path.read_text(encoding="ascii").strip()
    if not re.fullmatch("[a-f0-9]{32}", value):
        raise RuntimeError("Invalid server identifier; restore from backup")
    return value


def instance_id(directory):
    root = checked_directory(directory)
    path = root / ".server" / "instance.id"
    if not path.exists():
        try:
            with path.open("x", encoding="ascii") as stream:
                stream.write(uuid.uuid4().hex)
        except FileExistsError:
            pass
    return identifier(path)


def read_marker(root, owner):
    marker = root / ".server" / "volume.json"
    if marker.is_symlink():
        raise RuntimeError("Storage marker cannot be a symbolic link")
    try:
        value = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise VolumeError("Storage disk is missing or not initialized: " + str(root)) from None
    if value.get("server") != owner or not re.fullmatch(
        r"legacy|[a-f0-9]{32}", str(value.get("id", ""))
    ):
        raise VolumeError(
            "Storage belongs to another server or its marker is damaged: " + str(root)
        )
    return value["id"]


def prepare_volume(directory, volume):
    """Only explicit setup creates directories/markers. Runtime never formats a missing disk."""
    directory, volume = directory.resolve(), volume.resolve()
    if volume == Path(volume.anchor):
        raise ValueError("Choose a storage folder, not the root of a drive")
    owner = instance_id(directory)
    volume = checked_directory(volume)
    marker = volume / ".server" / "volume.json"
    if marker.exists():
        return read_marker(volume, owner)
    # Do not adopt another populated storage tree, or mix a new server into existing data.
    if any(any((volume / name).iterdir()) for name in ("users", "staging")) and volume != directory:
        raise RuntimeError("Choose an empty storage folder, or restore its original marker")
    value = {"id": "legacy" if volume == directory else uuid.uuid4().hex, "server": owner}
    with marker.open("x", encoding="utf-8") as stream:
        json.dump(value, stream)
    return value["id"]


class VolumePool:
    def __init__(self, directory, paths, database):
        self.state, self.db = directory.resolve(), database
        self.owner = instance_id(directory)
        self.managed = bool(paths)
        self.roots = {}
        if not paths:
            self.roots["legacy"] = self.state
        else:
            for path in paths:
                root = Path(path).resolve()
                if root.is_relative_to(Path(__file__).resolve().parent):
                    raise ValueError("Storage cannot be located inside the program files")
                if root != self.state and (
                    root.is_relative_to(self.state) or self.state.is_relative_to(root)
                ):
                    raise ValueError("Account and storage folders must be separate")
                ident = read_marker(root, self.owner)
                if ident in self.roots or root in self.roots.values():
                    raise ValueError("Storage folders must be unique")
                self.roots[ident] = root
        roots = list(self.roots.values())
        for index, first in enumerate(roots):
            for second in roots[index + 1 :]:
                if first.is_relative_to(second) or second.is_relative_to(first):
                    raise ValueError("Storage folders cannot contain each other")
        with database.connect() as db:
            referenced = {
                row[0]
                for row in db.execute(
                    "SELECT volume FROM entries WHERE kind='file' UNION SELECT volume FROM uploads WHERE state='uploading' UNION SELECT volume FROM garbage"
                )
            }
        if referenced - self.roots.keys():
            raise RuntimeError("Reconnect all disks referenced by stored files and uploads")
        for ident in self.roots:
            self.online(ident)

    def online(self, ident):
        if ident not in self.roots:
            raise VolumeError("Unknown storage volume; restore server configuration")
        root = self.roots[ident]
        if self.managed and read_marker(root, self.owner) != ident:
            raise VolumeError("Storage disk was replaced; reconnect the original disk")
        if not root.is_dir():
            raise VolumeError("Storage disk is unavailable")
        for name in ("users", "staging", ".server"):
            path = root / name
            if (
                not path.is_dir()
                or path.is_symlink()
                or (hasattr(path, "is_junction") and path.is_junction())
            ):
                raise VolumeError("Storage directory is missing or linked")
        return root

    def location(self, table, ident, volume=None):
        if volume is None:
            with self.db.connect() as db:
                row = db.execute("SELECT volume FROM " + table + " WHERE id=?", (ident,)).fetchone()
                if not row and table == "entries":
                    row = db.execute("SELECT volume FROM uploads WHERE id=?", (ident,)).fetchone()
            volume = row["volume"] if row else ("legacy" if "legacy" in self.roots else None)
        return self.online(volume)

    def device(self, ident):
        return self.online(ident).stat().st_dev

    def choose(self, db, size, reserve):
        # Different folders on one physical filesystem must share capacity reservations.
        devices = {ident: self.device(ident) for ident in self.roots}
        pending = {
            row["volume"]: row["reserved"]
            for row in db.execute(
                "SELECT volume,sum(size-received) AS reserved FROM uploads WHERE state='uploading' GROUP BY volume"
            )
        }
        stored = {
            row["volume"]: row["used"]
            for row in db.execute(
                "SELECT volume,sum(size) AS used FROM entries WHERE kind='file' GROUP BY volume"
            )
        }
        candidates = []
        device_free = {}
        for ident, root in self.roots.items():
            if devices[ident] not in device_free:
                device_free[devices[ident]] = shutil.disk_usage(root).free
            reserved = sum(
                pending.get(other, 0) for other in self.roots if devices[other] == devices[ident]
            )
            free = device_free[devices[ident]] - reserved - reserve
            if free >= size:
                candidates.append((free, -stored.get(ident, 0), ident))
        if not candidates:
            raise HTTPException(
                507, "Ни на одном выбранном диске не хватает места для целого файла"
            )
        return max(candidates)[2]

    @contextmanager
    def leases(self):
        with ExitStack() as stack:
            for root in sorted(set(self.roots.values()) | {self.state}, key=str):
                stack.enter_context(storage_lease(root, initialize=root == self.state))
            yield
