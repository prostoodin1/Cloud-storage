"""Run independently: python -m cloud_storage.identity.main --data-directory PATH.

Secrets come from service environment; never accept arbitrary forwarded headers.
Publish only through the dedicated trusted Cloudflare connector.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import smtplib
import ssl
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn

from cloud_storage.identity.app import IdentityConfig, create_app
from cloud_storage.identity.store import Store


def configured_app(directory: Path):
    required = (
        "CS_IDENTITY_ORIGIN",
        "CS_IDENTITY_EMAILS",
        "CS_IDENTITY_SMTP_HOST",
        "CS_IDENTITY_SMTP_FROM",
        "CS_IDENTITY_SMTP_USER",
        "CS_IDENTITY_SMTP_PASSWORD",
        "CS_IDENTITY_TURNSTILE_SECRET",
        "CS_IDENTITY_TURNSTILE_SITEKEY",
    )
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        raise ValueError("Не настроена служба аккаунтов: " + ", ".join(missing))
    origin = os.environ["CS_IDENTITY_ORIGIN"].rstrip("/")
    if not origin.startswith("https://"):
        raise ValueError("Public identity origin must use HTTPS")
    emails = frozenset(
        value.strip().casefold()
        for value in os.environ["CS_IDENTITY_EMAILS"].split(",")
        if value.strip()
    )
    if not emails:
        raise ValueError("Private pilot requires an explicit recipient allowlist")

    def mailer(email, purpose, link):
        if email not in emails:
            raise ValueError("Recipient is not enabled for this private pilot")
        message = EmailMessage()
        message["From"] = os.environ["CS_IDENTITY_SMTP_FROM"]
        message["To"] = email
        message["Subject"] = "Cloud Storage: " + (
            {'verify':'подтвердите email','email':'подтвердите новый email','bootstrap':'завершите настройку аккаунта'}.get(purpose,'восстановление пароля')
        )
        message.set_content(
            "Откройте ссылку в Cloud Storage:\n"
            + link
            + "\nЕсли вы не запрашивали это письмо, проигнорируйте его."
        )
        with smtplib.SMTP(
            os.environ["CS_IDENTITY_SMTP_HOST"],
            int(os.environ.get("CS_IDENTITY_SMTP_PORT", "587")),
            timeout=15,
        ) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(os.environ["CS_IDENTITY_SMTP_USER"], os.environ["CS_IDENTITY_SMTP_PASSWORD"])
            smtp.send_message(message)

    def captcha(value, ip, action):
        try:
            from urllib.parse import urlencode

            body = urlencode(
                {"secret": os.environ["CS_IDENTITY_TURNSTILE_SECRET"], "response": value}
            ).encode()
            request = urllib.request.Request(
                "https://challenges.cloudflare.com/turnstile/v0/siteverify", data=body
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                result = json.load(response)
            return (
                result.get("success") is True
                and result.get("hostname") == urlsplit(origin).hostname
                and result.get("action") == action
            )
        except (OSError, ValueError, KeyError):
            return False

    origins = frozenset(
        value.strip().rstrip("/")
        for value in os.environ.get("CS_IDENTITY_SERVER_ORIGINS", "").split(",")
        if value.strip()
    )
    if any(not value.startswith("https://") for value in origins):
        raise ValueError("Storage origins must be approved HTTPS origins")

    def enrollment_key(server_origin):
        import http.client

        parsed = urlsplit(server_origin)
        if server_origin not in origins:
            raise ValueError("Unapproved origin")
        connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=10)
        try:
            connection.request("GET", "/v1/identity/public-key")
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError("Storage server is not ready")
            return json.loads(response.read(4096))["public_key"]
        finally:
            connection.close()

    return create_app(
        IdentityConfig(
            directory,
            origin,
            emails,
            mailer,
            captcha,
            os.environ["CS_IDENTITY_TURNSTILE_SITEKEY"],
            origins,
            enrollment_key,
        )
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-directory", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8775)
    parser.add_argument("--backup", type=Path)
    parser.add_argument('--bootstrap-owner', help='Send a one-use first-account setup email from the local operator console')
    parser.add_argument('--configure-secrets', action='store_true', help='Read secrets without echo and protect with Windows DPAPI')
    parser.add_argument(
        "--config", type=Path, help="Private JSON file containing CS_IDENTITY_* settings"
    )
    args = parser.parse_args()
    if args.configure_secrets:
        if os.name != 'nt' or not args.config:
            raise ValueError('Use --config with --configure-secrets on the Windows identity host')
        import win32crypt
        secret_file = args.config.with_suffix('.secrets.bin')
        values = json.loads(win32crypt.CryptUnprotectData(secret_file.read_bytes(), None, None, None, 0)[1]) if secret_file.exists() else {}
        values['CS_IDENTITY_SMTP_PASSWORD'] = getpass.getpass('SMTP app password (hidden): ')
        if not values.get('CS_IDENTITY_TURNSTILE_SECRET'):
            values['CS_IDENTITY_TURNSTILE_SECRET'] = getpass.getpass('Turnstile secret (hidden): ')
        if not all(values.get(key) for key in ['CS_IDENTITY_SMTP_PASSWORD','CS_IDENTITY_TURNSTILE_SECRET']):
            raise ValueError('Configuration cancelled: both secrets are required')
        protected = win32crypt.CryptProtectData(json.dumps(values).encode(), 'Cloud Storage identity secrets', None, None, None, 0)
        payload = protected[1] if isinstance(protected, tuple) else protected
        temporary = secret_file.with_suffix('.tmp')
        temporary.write_bytes(payload)
        os.replace(temporary, secret_file)
        settings = json.loads(args.config.read_text(encoding='utf-8'))
        for key in values:
            settings.pop(key, None)
        settings['CS_IDENTITY_SECRET_FILE'] = str(secret_file.resolve())
        args.config.write_text(json.dumps(settings, indent=2), encoding='utf-8')
        print('Secrets protected with Windows DPAPI. Run the identity host as this Windows account.')
        return
    if args.backup:
        if not (args.data_directory/'identity.sqlite3').exists() or not (args.data_directory/'signing.pem').exists():
            raise ValueError('The identity database and signing key must exist before backup')
        if (args.backup/'identity.sqlite3').exists() or (args.backup/'signing.pem').exists():
            raise ValueError('Choose a new backup directory; existing backups are never overwritten')
        args.backup.mkdir(parents=True, exist_ok=True)
        Store(args.data_directory / "identity.sqlite3").backup(args.backup / "identity.sqlite3")
        shutil.copyfile(args.data_directory / "signing.pem", args.backup / "signing.pem")
        (args.backup / "signing.pem").chmod(0o600)
        return
    if args.config:
        settings = json.loads(args.config.read_text(encoding="utf-8"))
        for key, value in settings.items():
            if not key.startswith("CS_IDENTITY_") or not isinstance(value, str):
                raise ValueError(
                    "Private configuration must contain only CS_IDENTITY_* string settings"
                )
            os.environ[key] = value
    if os.environ.get('CS_IDENTITY_SECRET_FILE'):
        if os.name != 'nt':
            raise ValueError('DPAPI secret files require the configured Windows account')
        import win32crypt
        payload = win32crypt.CryptUnprotectData(Path(os.environ['CS_IDENTITY_SECRET_FILE']).read_bytes(), None, None, None, 0)[1]
        secret_values = json.loads(payload)
        for key, value in secret_values.items():
            if key not in {'CS_IDENTITY_SMTP_PASSWORD','CS_IDENTITY_TURNSTILE_SECRET'} or not isinstance(value, str):
                raise ValueError('Invalid secret configuration')
            os.environ[key] = value
    app = configured_app(args.data_directory)
    if args.bootstrap_owner:
        from cloud_storage.identity.bootstrap import invite_owner
        sent = invite_owner(app,args.bootstrap_owner)
        print('Owner setup email sent. No password or setup token printed.' if sent else 'Owner account is already configured. No changes made.')
        return
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=args.port,
        proxy_headers=False,
        access_log=False,
    )


if __name__ == "__main__":
    main()
