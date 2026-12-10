import os
from contextlib import contextmanager


def checked_directory(root):
    root = root.resolve()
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
    ):
        path = root / ".server" / name
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise RuntimeError("Links inside storage are not supported")
    return root


@contextmanager
def storage_lease(root):
    path = checked_directory(root) / ".server" / "run.lock"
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
