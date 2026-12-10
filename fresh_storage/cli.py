import argparse
import logging
from pathlib import Path

import uvicorn

from .app import create_app
from .mail import configured_mailer
from .settings import Settings


def main():
    parser = argparse.ArgumentParser(description="Cloud Storage — сервер и сайт личных файлов")
    parser.add_argument("--directory", type=Path, default=Path("data"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8800)
    parser.add_argument("--public-url", default="http://127.0.0.1:8800")
    parser.add_argument("--mail-config", type=Path)
    parser.add_argument("--check-mail", action="store_true")
    parser.add_argument("--close-registration", action="store_true")
    parser.add_argument("--quota-gb", type=int)
    parser.add_argument("--ssl-cert", type=str)
    parser.add_argument("--ssl-key", type=str)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        mailer = configured_mailer(args.mail_config)
        if args.check_mail:
            mailer.check()
            print("SMTP: подключение и авторизация работают. Письмо не отправлялось.")
            return 0
        settings = Settings(
            args.directory,
            public_url=args.public_url,
            signup=not args.close_registration,
            quota_bytes=args.quota_gb * 1024**3 if args.quota_gb else None,
        )
        app = create_app(settings, mailer)
    except Exception:
        logging.error(
            "Не удалось подготовить сервер. Проверьте каталог хранения и SMTP-конфигурацию; секреты не выводятся."
        )
        return 1
    print(
        f"Cloud Storage: {settings.origin}\nФайлы: {settings.directory.resolve()}\nОстановка: Ctrl+C"
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        ssl_certfile=args.ssl_cert,
        ssl_keyfile=args.ssl_key,
        access_log=False,
        limit_concurrency=128,
        timeout_keep_alive=10,
    )
    return 0
