import os
from contextlib import contextmanager
from pathlib import Path


def checked_directory(root):
    root = root.resolve()
    if root == Path(root.anchor) or root.is_relative_to(Path(__file__).resolve().parent):
        raise ValueError("Choose a dedicated storage folder outside the program files")
    root.mkdir(parents=True, exist_ok=True)
    for name in (".server", "users", "staging"):
        path = root / name
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise RuntimeError("Links inside storage are not supported")
        path.mkdir(exist_ok=True)
    for name in (
        "storage.sqlite3",
        "storage.sqlite3-wal",
        "storage.sqlite3-shm",
        "share.key",
        "run.lock",
        "instance.id",
        "volume.json",
    ):
        path = root / ".server" / name
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise RuntimeError("Links inside storage are not supported")
    return root


@contextmanager
def storage_lease(root, initialize=True):
    if initialize:
        root = checked_directory(root)
    elif not root.is_dir() or not (root / ".server").is_dir():
        raise RuntimeError("Storage disk is unavailable")
    path = root / ".server" / "run.lock"
    if path.is_symlink():
        raise RuntimeError("Storage lock cannot be a symbolic link")
    with path.open("a+b") as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError(
                "This storage directory is already served by another process"
            ) from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
