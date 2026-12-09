"""System-browser login with PKCE; only the refresh credential is persisted."""

from __future__ import annotations

import hashlib
import http.client
import json
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from cloud_storage.client.settings import RemoteSessionVault
from cloud_storage.identity.crypto import b64

IDENTITY_ORIGIN = "https://cloud-storage-site.prosto-v-odin1.workers.dev"
_LOCK = threading.RLock()


class IdentityClient:
    def __init__(self, directory, origin=IDENTITY_ORIGIN):
        self.origin = origin.rstrip("/")
        parsed = urlsplit(self.origin)
        if (
            parsed.scheme != "https"
            or parsed.username
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Identity origin must be a fixed HTTPS origin")
        self.vault = RemoteSessionVault(directory, "identity-global-v2")
        self.access = ""
        self.expires = 0

    def request(self, path, body=None, authenticated=True, method=None):
        with _LOCK:
            if authenticated and time.time() >= self.expires - 30:
                refresh = self.vault.load()
                if not refresh:
                    raise ValueError("Войдите в Cloud Storage через браузер")
                self._save(
                    self.request(
                        "/v2/oauth/token",
                        {"grant_type": "refresh_token", "refresh_token": refresh},
                        False,
                    )
                )
            parsed = urlsplit(self.origin)
            connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=20)
            headers = {"Content-Type": "application/json"}
            if authenticated:
                headers["Authorization"] = "Bearer " + self.access
            try:
                connection.request(
                    method or ("POST" if body is not None else "GET"),
                    path,
                    json.dumps(body).encode() if body is not None else None,
                    headers,
                )
                response = connection.getresponse()
                raw = response.read(1024 * 1024)
                data = json.loads(raw)
                if response.status >= 300:
                    raise ValueError(data.get("detail", "Служба аккаунтов недоступна"))
                return data
            finally:
                connection.close()

    def _save(self, data):
        self.vault.store(data["refresh_token"])
        self.access = data["access_token"]
        self.expires = time.time() + data["expires_in"]

    def login(self):
        self.request("/v2/config", authenticated=False)
        verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
        result = {}

        class Callback(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                params = parse_qs(url.query)
                if url.path != "/callback" or not secrets.compare_digest(
                    params.get("state", [""])[0], state
                ):
                    self.send_error(400)
                    return
                code = params.get("code", [""])[0]
                if not code or len(code) > 256:
                    self.send_error(400)
                    return
                result["code"] = code
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write("Вход подтверждён. Вернитесь в Cloud Storage.".encode())

        with HTTPServer(("127.0.0.1", 0), Callback) as server:
            server.timeout = 1
            redirect = f"http://127.0.0.1:{server.server_port}/callback"
            params = {
                "client_id": "windows",
                "redirect_uri": redirect,
                "state": state,
                "code_challenge": b64(hashlib.sha256(verifier.encode()).digest()),
            }
            webbrowser.open(self.origin + "/account/#" + urlencode(params))
            deadline = time.monotonic() + 180
            while not result and time.monotonic() < deadline:
                server.handle_request()
            if not result:
                raise TimeoutError("Вход не завершён. Повторите попытку")
        self._save(
            self.request(
                "/v2/oauth/token",
                {
                    "grant_type": "authorization_code",
                    "client_id": "windows",
                    "redirect_uri": redirect,
                    "code": result["code"],
                    "code_verifier": verifier,
                },
                False,
            )
        )
        return self.request("/v2/servers")["servers"]

    def ticket(self, server):
        return self.request("/v2/servers/" + server + "/ticket", {})


def refreshed_ticket(directory, value, server_url, force=False):
    """Refresh only identity tickets; legacy device credentials are unchanged."""
    if not value or not value.startswith("csi_"):
        return value
    from cloud_storage.identity.crypto import unb64

    claims = json.loads(unb64(value[4:].split(".")[0]))
    if claims["iss"] != IDENTITY_ORIGIN:
        raise ValueError("Неизвестная служба входа")
    if not force and time.time() < claims["exp"] - 60:
        return value
    grant = IdentityClient(directory).ticket(claims["aud"])
    if grant["server_url"].rstrip("/") != server_url.rstrip("/"):
        raise ValueError("Адрес сервера изменился. Откройте его заново из списка")
    renewed = "csi_" + grant["ticket"]
    from cloud_storage.client.settings import ClientSettingsStore, DeviceTokenVault

    for profile in ClientSettingsStore(directory).list_profiles():
        if profile.server_id == claims["aud"] and profile.server_url.rstrip(
            "/"
        ) == server_url.rstrip("/"):
            DeviceTokenVault(directory, profile.profile_id).store(renewed)
    return renewed
