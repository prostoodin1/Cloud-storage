from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import ssl
import threading
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any, Never

from cloud_storage.client.settings import validate_server_url
from cloud_storage.retry import retry_after_seconds


class ClientConnectionError(ConnectionError):
    pass


class ClientApiError(RuntimeError):
    def __init__(self, status_code: int, detail: str, retry_after: float | None = None) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.retry_after = retry_after


class CertificateMismatch(ClientConnectionError):
    pass


class TransferInterrupted(ClientConnectionError):
    pass


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, certificate_fingerprint: str, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.certificate_fingerprint = certificate_fingerprint

    def connect(self) -> None:
        super().connect()
        if self.sock is None:
            raise ClientConnectionError("Защищённое соединение с сервером не установлено")
        certificate = self.sock.getpeercert(binary_form=True)
        actual = hashlib.sha256(certificate).hexdigest().casefold()
        if actual != self.certificate_fingerprint:
            self.close()
            raise CertificateMismatch("Сертификат сервера не совпадает с приглашением")


class ClientApi:
    def __init__(
        self,
        server_url: str,
        token: str | None = None,
        certificate_fingerprint: str = "",
        remote_session: str | None = None,
    ) -> None:
        self.server_url = validate_server_url(server_url)
        self.token = token
        self.certificate_fingerprint = certificate_fingerprint.replace(":", "").casefold()
        self.remote_session = remote_session
        if self.certificate_fingerprint and (
            len(self.certificate_fingerprint) != 64
            or any(
                character not in "0123456789abcdef" for character in self.certificate_fingerprint
            )
        ):
            raise ValueError("Повреждены данные защиты сервера в приглашении")
        self._parsed = urllib.parse.urlsplit(self.server_url)
        self._json_connections = threading.local()

    def close(self) -> None:
        """Release the calling worker's reusable connection."""
        connection = getattr(self._json_connections, "connection", None)
        if connection is not None:
            connection.close()
            self._json_connections.connection = None

    def health(self, *, timeout: float = 8.0) -> dict[str, Any]:
        return self._json_request("/v1/health", timeout=timeout)

    def redeem_invitation(
        self,
        code: str,
        password: str | None,
        device_name: str,
        platform: str,
    ) -> dict[str, Any]:
        # Links and QR codes carry a one-time secret, not the user's password.
        # Legacy Core requires this field to exist and validates it as a string;
        # an empty string is therefore the compatible representation of "no
        # password". JSON null is rejected and omitting it is rejected too.
        payload: dict[str, Any] = {
            "code": code,
            "password": password or "",
            "device_name": device_name,
            "platform": platform,
        }
        return self._json_request(
            "/v1/pairing/redeem",
            method="POST",
            payload=payload,
            timeout=10.0,
        )

    def login_new_device(
        self,
        username: str,
        password: str,
        device_name: str,
        platform: str,
    ) -> dict[str, Any]:
        try:
            return self._json_request('/v1/auth/sign-in', method='POST', payload={
                'username': username, 'password': password, 'device_name': device_name, 'platform': platform,
            }, timeout=12.0)
        except ClientApiError as error:
            if error.status_code != 404:
                raise
        return self._json_request(
            "/v1/auth/device-login",
            method="POST",
            payload={
                "username": username,
                "password": password,
                "device_name": device_name,
                "platform": platform,
                "remember": True,
            },
            timeout=10.0,
        )

    def signup(self, username, password):
        return self._json_request('/v1/auth/signup', method='POST',
            payload={'username': username, 'password': password}, timeout=15.0)

    def register_account(self, username, password, invitation, device_name, platform):
        return self._json_request('/v1/auth/register', method='POST', payload={
            'username': username, 'password': password, 'invitation': invitation,
            'device_name': device_name, 'platform': platform,
        }, timeout=15.0)

    def login_google_device(self, id_token: str, device_name: str, platform: str) -> dict[str, Any]:
        return self._json_request(
            "/v1/auth/google-device-login",
            method="POST",
            payload={"id_token": id_token, "device_name": device_name, "platform": platform},
            timeout=20.0,
        )

    def pairing_status(self) -> dict[str, Any]:
        return self._json_request("/v1/pairing/status")

    def account(self) -> dict[str, Any]:
        return self._json_request("/v1/account")

    def change_account_credentials(
        self,
        *,
        username: str,
        new_password: str | None = None,
        current_password: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"username": username}
        if current_password is not None:
            payload["current_password"] = current_password
        if new_password is not None:
            payload["new_password"] = new_password
        return self._json_request("/v1/account", method="PATCH", payload=payload, timeout=15.0)

    def create_remote_session(self, username: str, password: str) -> dict[str, Any]:
        return self._json_request(
            "/v1/remote/session",
            method="POST",
            payload={"username": username, "password": password},
            timeout=10.0,
        )

    def list_spaces(self) -> list[dict[str, Any]]:
        return self._json_request("/v1/spaces")

    def list_entries(self, space_id: str, directory: str = "") -> list[dict[str, Any]]:
        query = urllib.parse.urlencode({"directory": directory})
        return self._json_request(
            f"/v1/spaces/{urllib.parse.quote(space_id, safe='')}/entries?{query}"
        )

    def create_share(
        self,
        space_id: str,
        logical_path: str,
        kind: str = "file",
        ttl_hours: int = 24 * 7,
    ) -> dict[str, Any]:
        return self._json_request(
            "/v1/shares",
            method="POST",
            payload={
                "space_id": space_id,
                "logical_path": logical_path,
                "kind": kind,
                "ttl_hours": ttl_hours,
            },
        )

    def create_directory(self, space_id: str, logical_path: str) -> dict[str, Any]:
        return self._json_request(
            f"/v1/spaces/{urllib.parse.quote(space_id, safe='')}/directories",
            method="POST",
            payload={"logical_path": logical_path},
        )

    def delete_directory(self, space_id: str, logical_path: str) -> bool:
        result = self._json_request(
            f"/v1/spaces/{urllib.parse.quote(space_id, safe='')}/directories/"
            f"{urllib.parse.quote(logical_path, safe='/')}",
            method="DELETE",
        )
        return bool(result.get("deleted"))

    def move_entry(
        self,
        space_id: str,
        source_path: str,
        destination_path: str,
        kind: str,
    ) -> dict[str, Any]:
        return self._json_request(
            f"/v1/spaces/{urllib.parse.quote(space_id, safe='')}/moves",
            method="POST",
            payload={
                "source_path": source_path,
                "destination_path": destination_path,
                "kind": kind,
            },
        )

    def upload_file(
        self,
        space_id: str,
        logical_path: str,
        source: Path,
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        size = source.stat().st_size
        route = self._file_route(space_id, logical_path)
        connection = self._connection(timeout=30.0)
        headers = self._headers()
        headers.update(
            {
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
                "Accept": "application/json",
            }
        )
        try:
            connection.putrequest("PUT", route)
            for key, value in headers.items():
                connection.putheader(key, value)
            connection.endheaders()
            sent = 0
            with source.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    connection.send(chunk)
                    sent += len(chunk)
                    if progress:
                        progress(sent, size)
            response = connection.getresponse()
            body = response.read()
            if response.status >= 400:
                self._raise_api_error(response.status, body)
            return json.loads(body.decode("utf-8"))
        except CertificateMismatch:
            raise
        except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
            raise ClientConnectionError("server connection failed during upload") from exc
        finally:
            connection.close()

    def download_file(
        self,
        space_id: str,
        logical_path: str,
        destination: Path,
        progress: Callable[[int, int], None] | None = None,
        *,
        expected_sha256: str = "",
        should_continue: Callable[[], bool] | None = None,
    ) -> Path:
        expected_sha256 = expected_sha256.casefold()
        if expected_sha256 and not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
            raise ValueError("invalid expected SHA-256")
        route = self._file_route(space_id, logical_path)
        connection = self._connection(timeout=30.0)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".part")
        existing = temporary.stat().st_size if temporary.exists() else 0
        if not expected_sha256:
            existing = 0  # Without an immutable identity, joining versions is unsafe.
        headers = self._headers()
        if existing:
            headers["Range"] = f"bytes={existing}-"
            if expected_sha256:
                headers["If-Range"] = f'"sha256:{expected_sha256}"'
        try:
            connection.request("GET", route, headers=headers)
            response = connection.getresponse()
            if response.status == 416 and existing and expected_sha256:
                response.read()
                with temporary.open("rb") as handle:
                    complete = hashlib.file_digest(handle, "sha256").hexdigest() == expected_sha256
                if complete:
                    os.replace(temporary, destination)
                    return destination
                temporary.unlink(missing_ok=True)
                raise ClientConnectionError("saved download fragment was invalid; retry from the beginning")
            if response.status >= 400:
                self._raise_api_error(response.status, response.read(), response.getheader("Retry-After"))
            actual_etag = response.getheader("ETag")
            if expected_sha256 and actual_etag and actual_etag != f'"sha256:{expected_sha256}"':
                raise ClientApiError(409, "Файл на сервере изменён; обновите список и повторите скачивание")
            append = existing > 0 and response.status == 206
            received = existing if append else 0
            content_range = response.getheader("Content-Range", "")
            if response.status == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
                if (
                    match is None
                    or int(match[1]) != existing
                    or int(match[2]) < int(match[1])
                    or int(match[3]) <= int(match[2])
                ):
                    raise ClientConnectionError("server returned an invalid download range")
            if "/" in content_range:
                total = int(content_range.rsplit("/", 1)[1])
            else:
                total = received + int(response.getheader("Content-Length", "0"))
            if progress:
                progress(received, total)
            with temporary.open("ab" if append else "wb") as handle:
                next_continue_check = 0.0
                while chunk := response.read(1024 * 1024):
                    now = time.monotonic()
                    if should_continue is not None and now >= next_continue_check:
                        if not should_continue():
                            raise TransferInterrupted("transfer paused")
                        next_continue_check = now + 0.25
                    handle.write(chunk)
                    received += len(chunk)
                    if progress:
                        progress(received, total)
                if (response.getheader("Content-Length") is not None or content_range) and received != total:
                    raise ClientConnectionError("download interrupted before the declared length")
                handle.flush()
                os.fsync(handle.fileno())
            if expected_sha256:
                digest = hashlib.sha256()
                with temporary.open("rb") as handle:
                    while chunk := handle.read(4 * 1024 * 1024):
                        digest.update(chunk)
                if digest.hexdigest().casefold() != expected_sha256.casefold():
                    temporary.unlink(missing_ok=True)
                    raise ClientConnectionError("downloaded file SHA-256 does not match")
            os.replace(temporary, destination)
            return destination
        except (CertificateMismatch, TransferInterrupted):
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise ClientConnectionError("server connection failed during download") from exc
        finally:
            connection.close()

    def delete_file(self, space_id: str, logical_path: str) -> dict[str, Any]:
        return self._json_request(self._file_route(space_id, logical_path), method="DELETE")

    def create_resumable_upload(
        self,
        space_id: str,
        logical_path: str,
        size_bytes: int,
        *,
        content_type: str = "application/octet-stream",
        sha256: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "logical_path": logical_path,
            "size_bytes": size_bytes,
            "content_type": content_type,
        }
        if sha256:
            payload["sha256"] = sha256
        return self._json_request(
            f"/v1/spaces/{urllib.parse.quote(space_id, safe='')}/uploads",
            method="POST",
            payload=payload,
            timeout=10.0,
        )

    def resumable_upload_status(self, upload_id: str) -> dict[str, Any]:
        return self._json_request(f"/v1/uploads/{urllib.parse.quote(upload_id, safe='')}")

    def append_resumable_upload(
        self,
        upload_id: str,
        offset: int,
        payload: bytes,
    ) -> dict[str, Any]:
        if not payload:
            raise ValueError("upload chunk cannot be empty")
        return self._json_request(
            f"/v1/uploads/{urllib.parse.quote(upload_id, safe='')}",
            method="PATCH",
            body=payload,
            headers={
                "Content-Type": "application/offset+octet-stream",
                "Upload-Offset": str(offset),
            },
            timeout=30.0,
        )

    def complete_resumable_upload(
        self, upload_id: str, *, should_continue: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        # Every poll is bounded; hashing a large file is not bounded by the
        # request timeout. Only this idempotent completion endpoint is polled.
        while True:
            if should_continue and not should_continue():
                raise TransferInterrupted("transfer paused during verification")
            result = self._json_request(
                f"/v1/uploads/{urllib.parse.quote(upload_id, safe='')}/complete",
                method="POST",
                headers={"Prefer": "respond-async"},
                timeout=30.0,
            )
            if not isinstance(result, dict):
                raise ClientConnectionError("Сервер вернул неверный результат проверки файла")
            if result.get("completion_pending") is not True:
                return result  # Includes synchronous replies from older cores.
            for _ in range(10):
                if should_continue and not should_continue():
                    raise TransferInterrupted("transfer paused during verification")
                time.sleep(0.2)

    def cancel_resumable_upload(self, upload_id: str) -> bool:
        result = self._json_request(
            f"/v1/uploads/{urllib.parse.quote(upload_id, safe='')}",
            method="DELETE",
        )
        return bool(result.get("cancelled"))

    def _json_request(
        self,
        route: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> Any:
        if payload is not None and body is not None:
            raise ValueError("request cannot contain both JSON payload and raw body")
        request_body = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else body
        )
        request_headers = self._headers()
        if payload is not None:
            request_headers["Content-Type"] = "application/json"
        if headers:
            request_headers.update(headers)
        for attempt in range(2):
            connection = getattr(self._json_connections, "connection", None)
            if connection is not None and time.monotonic() - self._json_connections.last_used >= 2:
                self.close()
                connection = None
            reused = connection is not None
            if connection is None:
                connection = self._connection(timeout=timeout)
                self._json_connections.connection = connection
            try:
                connection.timeout = timeout
                if connection.sock is not None:
                    connection.sock.settimeout(timeout)
                connection.request(method, route, body=request_body, headers=request_headers)
                response = connection.getresponse()
                content = response.read()
                self._json_connections.last_used = time.monotonic()
                if response.will_close:
                    self.close()
                if response.status >= 400:
                    if response.status == 403 and attempt == 0 and method == 'GET' and self.token and self.token.startswith('csi_'):
                        from cloud_storage.client.identity import refreshed_ticket
                        from cloud_storage.client.settings import default_client_data_directory
                        self.token = refreshed_ticket(default_client_data_directory(), self.token, self.server_url, force=True)
                        request_headers['Authorization'] = 'Bearer '+self.token
                        continue
                    self._raise_api_error(response.status, content, response.getheader("Retry-After"))
                return json.loads(content.decode("utf-8")) if content else None
            except ClientApiError:
                raise
            except CertificateMismatch:
                self.close()
                raise
            except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
                self.close()
                # An idle peer may have closed keep-alive. Only retry reads:
                # blindly replaying POST/PATCH can duplicate a committed action.
                if reused and attempt == 0 and method == "GET":
                    continue
                raise ClientConnectionError(
                    "Сервер недоступен. Проверьте, что серверное ядро запущено и выбранный "
                    "способ доступа — локальная сеть или интернет — сейчас включён."
                ) from exc
        raise ClientConnectionError("server connection failed")

    def _headers(self) -> dict[str, str]:
        # Public zrok frontends may otherwise return an HTML consent page to an API client.
        headers = {"Accept": "application/json", "skip_zrok_interstitial": "1"}
        if self.token and self.token.startswith('csi_'):
            from cloud_storage.client.identity import refreshed_ticket
            from cloud_storage.client.settings import default_client_data_directory
            self.token = refreshed_ticket(default_client_data_directory(), self.token, self.server_url)
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.remote_session:
            headers["X-Cloud-Remote-Session"] = self.remote_session
        return headers

    def _connection(self, timeout: float) -> http.client.HTTPConnection:
        host = self._parsed.hostname or ""
        if self._parsed.scheme == "https":
            if self.certificate_fingerprint:
                return PinnedHTTPSConnection(
                    host,
                    self._parsed.port or 443,
                    timeout=timeout,
                    context=ssl._create_unverified_context(),  # noqa: SLF001 - exact pin below
                    certificate_fingerprint=self.certificate_fingerprint,
                )
            return http.client.HTTPSConnection(
                host,
                self._parsed.port or 443,
                timeout=timeout,
                context=ssl.create_default_context(),
            )
        return http.client.HTTPConnection(host, self._parsed.port or 80, timeout=timeout)

    def _file_route(self, space_id: str, logical_path: str) -> str:
        return (
            f"/v1/spaces/{urllib.parse.quote(space_id, safe='')}/files/"
            f"{urllib.parse.quote(logical_path, safe='/')}"
        )

    @staticmethod
    def _raise_api_error(status_code: int, body: bytes, retry_after: str | None = None) -> Never:
        try:
            error = json.loads(body.decode("utf-8"))
            detail = error.get("detail", "request failed")
            if detail == "no configured storage root has enough safe free space":
                detail = "На сервере нет хранилища с достаточным безопасным запасом места. Проверьте диски в Server Manager."
            elif isinstance(detail, str) and detail in {"personal storage quota is exhausted", "upload exceeds personal storage quota"}:
                detail = "Квота пользователя или пространства исчерпана. Обратитесь к администратору сервера."
            elif error.get("code") in {"io_unavailable", "metadata_io_unavailable"}:
                detail = "Хранилище сервера временно недоступно. Проверьте подключение диска и права доступа; повторите передачу после восстановления."
            elif error.get("code") in {"storage_full", "metadata_full"}:
                detail = "На сервере закончилось место. Освободите место или выберите другое хранилище."
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            detail = "request failed"
        raise ClientApiError(status_code, str(detail), retry_after_seconds(retry_after))
