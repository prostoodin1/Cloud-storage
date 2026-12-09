import json
import os
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path


@dataclass
class SMTPMailer:
    host: str
    port: int
    sender: str
    username: str
    password: str

    def connection(self):
        context = ssl.create_default_context()
        if self.port == 465:
            smtp = smtplib.SMTP_SSL(self.host, self.port, timeout=15, context=context)
        else:
            smtp = smtplib.SMTP(self.host, self.port, timeout=15)
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
        try:
            smtp.login(self.username, self.password)
        except Exception:
            smtp.close()
            raise
        return smtp

    def check(self):
        with self.connection():
            return True

    def send(self, email: str, purpose: str, link: str):
        titles = {"verify": "подтвердите почту", "reset": "восстановление доступа"}
        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = email
        message["Subject"] = "Cloud Storage: " + titles[purpose]
        message.set_content(
            "Cloud Storage\n\n"
            + (
                "Подтвердите адрес почты, чтобы открыть свою папку.\n"
                if purpose == "verify"
                else "Задайте новый пароль по ссылке.\n"
            )
            + link
            + "\n\nСсылка одноразовая. Если вы не запрашивали это письмо, проигнорируйте его."
        )
        with self.connection() as smtp:
            smtp.send_message(message)


def configured_mailer(path: Path | None = None):
    values = dict(os.environ)
    if path:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
        # Reuse SMTP settings only; never import old accounts, sessions or files.
        for key in ("HOST", "PORT", "FROM", "USER", "PASSWORD"):
            value = config.get("SMTP_" + key, config.get("CS_IDENTITY_SMTP_" + key))
            if value is not None:
                values["SMTP_" + key] = str(value)
        protected = config.get("SECRET_FILE", config.get("CS_IDENTITY_SECRET_FILE"))
        if protected:
            if os.name != "nt":
                raise ValueError("This mail configuration is protected for its Windows account")
            import win32crypt

            payload = win32crypt.CryptUnprotectData(
                Path(protected).read_bytes(), None, None, None, 0
            )[1]
            secrets = json.loads(payload)
            password = secrets.get("SMTP_PASSWORD", secrets.get("CS_IDENTITY_SMTP_PASSWORD"))
            if password:
                values["SMTP_PASSWORD"] = password
    required = ("SMTP_HOST", "SMTP_FROM", "SMTP_USER", "SMTP_PASSWORD")
    if not all(values.get(key) for key in required):
        raise ValueError(
            "Configure SMTP_HOST, SMTP_FROM, SMTP_USER and SMTP_PASSWORD, or --mail-config"
        )
    return SMTPMailer(
        values["SMTP_HOST"],
        int(values.get("SMTP_PORT", 587)),
        values["SMTP_FROM"],
        values["SMTP_USER"],
        values["SMTP_PASSWORD"],
    )
