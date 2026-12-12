from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    directory: Path
    public_url: str = "http://127.0.0.1:8800"
    name: str = "Cloud Storage"
    signup: bool = True
    access_mode: str = "open"
    minimum_free_bytes: int = 2 * 1024**3
    quota_bytes: int | None = None
    max_chunk_bytes: int = 8 * 1024**2
    session_days: int = 30
    receive_timeout: float = 60
    storage_directories: tuple[Path, ...] = ()
    mesh_config: Path | None = None
    mesh_network: Path | None = None

    def __post_init__(self):
        if self.access_mode not in {"open", "closed"}:
            raise ValueError("Invalid server access mode")
        value = urlsplit(self.public_url)
        if (
            value.scheme not in {"http", "https"}
            or not value.hostname
            or value.path not in {"", "/"}
            or value.username
            or value.password
            or value.query
            or value.fragment
        ):
            raise ValueError("Public URL must be an HTTP(S) origin without a path")
        if self.minimum_free_bytes < 0 or self.max_chunk_bytes < 1:
            raise ValueError("Invalid storage limits")
        if self.session_days < 1 or (self.quota_bytes is not None and self.quota_bytes < 0):
            raise ValueError("Invalid account limits")
        if self.receive_timeout <= 0:
            raise ValueError("Invalid request timeout")

    @property
    def origin(self):
        return self.public_url.rstrip("/")

    @property
    def secure_cookie(self):
        return self.origin.startswith("https://")
