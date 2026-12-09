from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from cloud_storage.deployment import CLOUD_ORIGIN


@dataclass(slots=True)
class ClientProfile:
    profile_id: str = "default"
    network_id: str = ""
    server_id: str = ""
    server_url: str = CLOUD_ORIGIN
    server_name: str = "Домашнее облако"
    certificate_fingerprint: str = ""
    device_id: str = ""
    device_name: str = ""
    device_status: str = "disconnected"
    username: str = ""
    download_directory: str = ""
    last_space_id: str = ""
    close_to_tray: bool = True
    open_downloads_automatically: bool = False
    drive_enabled: bool = True
    drive_letter: str = "S"
    drive_letters: dict[str, str] = field(default_factory=dict)
    trusted_endpoints: dict[str, str] = field(default_factory=dict)
    cache_limit_gib: int = 10
    extra_fields: dict = field(default_factory=dict, repr=False)

    @classmethod
    def from_dict(cls, value: dict | None) -> ClientProfile:
        value = value or {}
        allowed = {
            key: field for key, field in cls.__dataclass_fields__.items() if key != "extra_fields"
        }
        fields = {}
        for key, dataclass_field in allowed.items():
            if key in {"drive_letters", "trusted_endpoints"}:
                continue
            raw = value.get(key, dataclass_field.default)
            if isinstance(dataclass_field.default, bool):
                fields[key] = bool(raw)
            elif isinstance(dataclass_field.default, int):
                try:
                    fields[key] = int(raw)
                except (TypeError, ValueError):
                    fields[key] = dataclass_field.default
            else:
                fields[key] = str(raw)
        fields["cache_limit_gib"] = max(10, min(30, fields["cache_limit_gib"]))
        raw_letters = value.get("drive_letters") or {}
        fields["drive_letters"] = (
            {
                str(space_id): str(letter).strip().upper().rstrip(":")
                for space_id, letter in raw_letters.items()
                if isinstance(space_id, str) and isinstance(letter, str)
            }
            if isinstance(raw_letters, dict)
            else {}
        )
        fields["extra_fields"] = {key: item for key, item in value.items() if key not in allowed}
        endpoints = value.get("trusted_endpoints")
        fields["trusted_endpoints"] = {}
        if isinstance(endpoints, dict):
            for url, fingerprint in list(endpoints.items())[:8]:
                try:
                    url = validate_server_url(str(url))
                    fingerprint = str(fingerprint).replace(":", "").casefold()
                    if fingerprint and not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
                        continue
                    fields["trusted_endpoints"][url] = fingerprint
                except ValueError:
                    continue
        return cls(**fields)


def default_client_data_directory() -> Path:
    override = os.environ.get("CLOUD_STORAGE_CLIENT_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return local / "CloudStorageClient"
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return config_home / "cloud-storage-client"


class ClientSettingsStore:
    def __init__(self, data_directory: Path | None = None) -> None:
        self.data_directory = data_directory or default_client_data_directory()
        self.path = self.data_directory / "client-settings.json"
        self._document_extras: dict = {}

    def load(self) -> ClientProfile:
        profiles, active_profile_id = self._load_document()
        return next(
            (item for item in profiles if item.profile_id == active_profile_id),
            profiles[0],
        )

    def list_profiles(self) -> list[ClientProfile]:
        profiles, _ = self._load_document()
        return profiles

    def add_profile(self) -> ClientProfile:
        profiles, _ = self._load_document()
        profile = ClientProfile(
            profile_id=uuid.uuid4().hex,
            server_name="Новый сервер",
            download_directory=str(default_download_directory()),
            drive_letter=_next_drive_letter({item.drive_letter for item in profiles}),
        )
        profiles.append(profile)
        self._write_document(profiles, profile.profile_id)
        return profile

    def set_active(self, profile_id: str) -> ClientProfile:
        profiles, _ = self._load_document()
        selected = next((item for item in profiles if item.profile_id == profile_id), None)
        if selected is None:
            raise KeyError(profile_id)
        self._write_document(profiles, selected.profile_id)
        return selected

    def remove_profile(self, profile_id: str) -> ClientProfile:
        profiles, active_profile_id = self._load_document()
        remaining = [item for item in profiles if item.profile_id != profile_id]
        if len(remaining) == len(profiles):
            raise KeyError(profile_id)
        if not remaining:
            remaining = [ClientProfile(download_directory=str(default_download_directory()))]
        next_active = (
            active_profile_id
            if active_profile_id != profile_id
            and any(item.profile_id == active_profile_id for item in remaining)
            else remaining[0].profile_id
        )
        self._write_document(remaining, next_active)
        return next(item for item in remaining if item.profile_id == next_active)

    def _load_document(self) -> tuple[list[ClientProfile], str]:
        default = ClientProfile(download_directory=str(default_download_directory()))
        if not self.path.exists():
            return [default], default.profile_id
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("client settings root must be an object")
            raw_profiles = value.get("profiles")
            if isinstance(raw_profiles, list):
                self._document_extras = {
                    key: item
                    for key, item in value.items()
                    if key not in {"schema_version", "active_profile_id", "profiles"}
                }
                profiles = [
                    ClientProfile.from_dict(item) for item in raw_profiles if isinstance(item, dict)
                ]
                profiles = self._normalize_profiles(profiles)
                active = str(value.get("active_profile_id", ""))
                if not any(item.profile_id == active for item in profiles):
                    active = profiles[0].profile_id
                return profiles, active
            migrated = ClientProfile.from_dict(value)
            self._document_extras = {}
            migrated.profile_id = "default"
            if not migrated.download_directory:
                migrated.download_directory = str(default_download_directory())
            return [migrated], migrated.profile_id
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self._document_extras = {}
            return [default], default.profile_id

    def save(self, profile: ClientProfile, *, make_active: bool = True) -> None:
        validate_server_url(profile.server_url)
        profiles, active_profile_id = self._load_document()
        for index, existing in enumerate(profiles):
            if existing.profile_id == profile.profile_id:
                profiles[index] = profile
                break
        else:
            profiles.append(profile)
        self._write_document(
            profiles,
            profile.profile_id if make_active else active_profile_id,
        )

    def _normalize_profiles(self, profiles: list[ClientProfile]) -> list[ClientProfile]:
        result: list[ClientProfile] = []
        identifiers: set[str] = set()
        drive_letters: set[str] = set()
        for profile in profiles:
            candidate = re.sub(r"[^a-zA-Z0-9_-]", "", profile.profile_id)[:64]
            if not candidate or candidate in identifiers:
                candidate = uuid.uuid4().hex
            profile.profile_id = candidate
            if not profile.download_directory:
                profile.download_directory = str(default_download_directory())
            letter = profile.drive_letter.strip().upper().rstrip(":")
            if not re.fullmatch(r"[D-Z]", letter) or letter in drive_letters:
                letter = _next_drive_letter(drive_letters)
            profile.drive_letter = letter
            # The legacy single-drive preference is only a fallback. Reserving
            # it alongside per-space mappings makes the same profile collide
            # with itself and shifts the user's saved letters on every load.
            if not profile.drive_letters:
                drive_letters.add(letter)
            normalized_space_letters: dict[str, str] = {}
            for space_id, raw_letter in profile.drive_letters.items():
                space_id = re.sub(r"[^a-zA-Z0-9_-]", "", space_id)[:100]
                candidate_letter = raw_letter.strip().upper().rstrip(":")
                if not space_id:
                    continue
                if (
                    not re.fullmatch(r"[D-Z]", candidate_letter)
                    or candidate_letter in drive_letters
                ):
                    candidate_letter = _next_drive_letter(drive_letters)
                normalized_space_letters[space_id] = candidate_letter
                drive_letters.add(candidate_letter)
            profile.drive_letters = normalized_space_letters
            identifiers.add(candidate)
            result.append(profile)
        if not result:
            result.append(ClientProfile(download_directory=str(default_download_directory())))
        return result

    def ensure_space_drive_letters(
        self, profile: ClientProfile, space_ids: list[str], *, make_active: bool = True
    ) -> ClientProfile:
        all_profiles = self.list_profiles()
        used = {
            letter
            for item in all_profiles
            for letter in item.drive_letters.values()
            if item.profile_id != profile.profile_id
        }
        normalized: dict[str, str] = {}
        for space_id in space_ids:
            existing = profile.drive_letters.get(space_id, "")
            if re.fullmatch(r"[D-Z]", existing) and existing not in used:
                letter = existing
            else:
                letter = _next_drive_letter(used)
            normalized[space_id] = letter
            used.add(letter)
        profile.drive_letters = normalized
        self.save(profile, make_active=make_active)
        return profile

    def _write_document(self, profiles: list[ClientProfile], active_profile_id: str) -> None:
        profiles = self._normalize_profiles(profiles)
        if not any(item.profile_id == active_profile_id for item in profiles):
            active_profile_id = profiles[0].profile_id
        for profile in profiles:
            validate_server_url(profile.server_url)
        self.data_directory.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(
            prefix="client-settings-", suffix=".tmp", dir=self.data_directory
        )
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(
                    {
                        **self._document_extras,
                        "schema_version": 5,
                        "active_profile_id": active_profile_id,
                        "profiles": [
                            {
                                **item.extra_fields,
                                **{
                                    key: value
                                    for key, value in asdict(item).items()
                                    if key != "extra_fields"
                                },
                            }
                            for item in profiles
                        ],
                    },
                    handle,
                    ensure_ascii=False,
                    indent=2,
                )
                handle.flush()
                os.fsync(handle.fileno())
            if os.name != "nt":
                temporary.chmod(0o600)
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)


class DeviceTokenVault:
    def __init__(self, data_directory: Path, profile_id: str = "default") -> None:
        safe_profile_id = re.sub(r"[^a-zA-Z0-9_-]", "", profile_id)[:64]
        if not safe_profile_id:
            raise ValueError("invalid client profile id")
        self.profile_id = safe_profile_id
        self.path = data_directory / "tokens" / f"{safe_profile_id}.bin"
        self.legacy_path = data_directory / "device-token.bin"

    def store(self, token: str) -> None:
        if not token.startswith(("csd_", "csi_")) or len(token) < 50:
            raise ValueError("invalid device token")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = token.encode("utf-8")
        if os.name == "nt":
            import win32crypt

            protected = win32crypt.CryptProtectData(
                payload,
                "Cloud Storage device token",
                None,
                None,
                None,
                0,
            )
            payload = protected[1] if isinstance(protected, tuple) else protected
        temporary = self.path.with_suffix(".tmp")
        temporary.write_bytes(payload)
        if os.name != "nt":
            temporary.chmod(0o600)
        os.replace(temporary, self.path)

    def load(self) -> str | None:
        source = self.path
        migrate_legacy = (
            self.profile_id == "default" and not source.exists() and self.legacy_path.exists()
        )
        if migrate_legacy:
            source = self.legacy_path
        if not source.exists():
            return None
        try:
            payload = source.read_bytes()
            if os.name == "nt":
                import win32crypt

                unprotected = win32crypt.CryptUnprotectData(payload, None, None, None, 0)
                payload = unprotected[1] if isinstance(unprotected, tuple) else unprotected
            token = payload.decode("utf-8")
            if not token.startswith(("csd_", "csi_")) or len(token) < 50:
                return None
            if migrate_legacy:
                self.store(token)
                self.legacy_path.unlink(missing_ok=True)
            return token
        except (OSError, UnicodeDecodeError):
            return None

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)
        if self.profile_id == "default":
            self.legacy_path.unlink(missing_ok=True)


class RemoteSessionVault:
    def __init__(self, data_directory: Path, profile_id: str = "default") -> None:
        safe_profile_id = re.sub(r"[^a-zA-Z0-9_-]", "", profile_id)[:64]
        if not safe_profile_id:
            raise ValueError("invalid client profile id")
        self.path = data_directory / "sessions" / f"{safe_profile_id}.bin"
        self.identity = safe_profile_id == 'identity-global-v2'

    def store(self, token: str) -> None:
        if not (token.startswith('cir_') and len(token) >= 40 if self.identity else token.startswith('css_') and len(token) >= 80):
            raise ValueError("invalid internet session token")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = token.encode("utf-8")
        if os.name == "nt":
            import win32crypt

            protected = win32crypt.CryptProtectData(
                payload,
                "Cloud Storage internet session",
                None,
                None,
                None,
                0,
            )
            payload = protected[1] if isinstance(protected, tuple) else protected
        temporary = self.path.with_suffix(".tmp")
        temporary.write_bytes(payload)
        if os.name != "nt":
            temporary.chmod(0o600)
        os.replace(temporary, self.path)

    def load(self) -> str | None:
        if not self.path.exists():
            return None
        try:
            payload = self.path.read_bytes()
            if os.name == "nt":
                import win32crypt

                unprotected = win32crypt.CryptUnprotectData(payload, None, None, None, 0)
                payload = unprotected[1] if isinstance(unprotected, tuple) else unprotected
            token = payload.decode("utf-8")
            valid = token.startswith('cir_') and len(token) >= 40 if self.identity else token.startswith('css_') and len(token) >= 80
            return token if valid else None
        except (OSError, UnicodeDecodeError):
            return None

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


class AccountCredentialVault:
    """Per-server credentials protected by the current Windows account."""

    def __init__(self, data_directory: Path, profile_id: str = "default") -> None:
        safe_profile_id = re.sub(r"[^a-zA-Z0-9_-]", "", profile_id)[:64]
        if not safe_profile_id:
            raise ValueError("invalid client profile id")
        self.path = data_directory / "credentials" / f"{safe_profile_id}.bin"

    def store(self, username: str, password: str) -> None:
        username = username.strip().casefold()
        if not username or not password or len(password) > 4096:
            raise ValueError("invalid account credentials")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"username": username, "password": password},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if os.name == "nt":
            import win32crypt

            protected = win32crypt.CryptProtectData(
                payload,
                "Cloud Storage account credentials",
                None,
                None,
                None,
                0,
            )
            payload = protected[1] if isinstance(protected, tuple) else protected
        temporary = self.path.with_suffix(".tmp")
        temporary.write_bytes(payload)
        if os.name != "nt":
            temporary.chmod(0o600)
        os.replace(temporary, self.path)

    def load(self) -> tuple[str, str] | None:
        if not self.path.exists():
            return None
        try:
            payload = self.path.read_bytes()
            if os.name == "nt":
                import win32crypt

                unprotected = win32crypt.CryptUnprotectData(payload, None, None, None, 0)
                payload = unprotected[1] if isinstance(unprotected, tuple) else unprotected
            value = json.loads(payload.decode("utf-8"))
            username = str(value.get("username") or "").strip().casefold()
            password = str(value.get("password") or "")
            if not username or not password or len(password) > 4096:
                return None
            return username, password
        except (OSError, UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError):
            return None

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


def validate_server_url(value: str) -> str:
    candidate = value.strip().rstrip("/")
    parsed = urlsplit(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("server address must be an http:// or https:// URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("server address cannot contain credentials, query or fragment")
    if parsed.path not in {"", "/"}:
        raise ValueError("server address must not contain a path")
    loopback = parsed.hostname.casefold() in {"127.0.0.1", "::1", "localhost"}
    if parsed.scheme != "https" and not loopback:
        raise ValueError("remote servers require HTTPS")
    return candidate


def default_download_directory() -> Path:
    downloads = Path.home() / "Downloads"
    base = downloads if downloads.is_dir() else Path.home()
    return base / "Cloud Storage"


def _next_drive_letter(used: set[str]) -> str:
    normalized = {value.strip().upper().rstrip(":") for value in used}
    preferred = "STUVWXYZRQPONMLKJIHGFED"
    return next((letter for letter in preferred if letter not in normalized), "S")
