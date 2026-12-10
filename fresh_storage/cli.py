import argparse
import logging
from dataclasses import replace
from pathlib import Path

import uvicorn

from .app import create_app
from .mail import configured_mailer
from .profile import change_storage, configure, load_profile
from .settings import Settings


def main():
    parser = argparse.ArgumentParser(description="Cloud Storage — сервер и сайт личных файлов")
    parser.add_argument("--config", type=Path, help="Конфигурация этой установки сервера")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--configure", action="store_true", help="Выбрать диски и создать конфигурацию"
    )
    actions.add_argument("--add-storage", type=Path, help="Добавить папку для новых файлов")
    actions.add_argument("--remove-storage", type=Path, help="Убрать пустую папку из конфигурации")
    actions.add_argument(
        "--tui", action="store_true", help="Открыть терминальную панель управления"
    )
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--public-url")
    parser.add_argument("--mail-config", type=Path)
    parser.add_argument("--check-mail", action="store_true")
    parser.add_argument("--close-registration", action="store_true", default=None)
    parser.add_argument("--quota-gb", type=int)
    parser.add_argument("--ssl-cert", type=str)
    parser.add_argument("--ssl-key", type=str)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"
    )
    try:
        if args.tui:
            from .tui import launch

            launch(
                args.config or Path("server.json"),
                args.mail_config.resolve() if args.mail_config else None,
            )
            return 0
        if args.configure:
            configure(
                args.config or Path("server.json"),
                args.mail_config.resolve() if args.mail_config else None,
            )
            return 0
        if args.add_storage or args.remove_storage:
            if not args.config:
                raise ValueError("Specify --config for this server")
            change_storage(
                args.config,
                args.add_storage or args.remove_storage,
                remove=args.remove_storage is not None,
            )
            return 0
        if args.config:
            settings, host, port, mail_config = load_profile(args.config)
        else:
            port = args.port if args.port is not None else 8800
            settings = Settings(
                args.directory or Path("data"),
                public_url=args.public_url or f"http://127.0.0.1:{port}",
            )
            host, mail_config = "127.0.0.1", None
        changes = {}
        for field in ("directory", "public_url"):
            if getattr(args, field) is not None:
                changes[field] = getattr(args, field)
        if args.close_registration:
            changes["signup"] = False
        if args.quota_gb is not None:
            changes["quota_bytes"] = args.quota_gb * 1024**3
        settings = replace(settings, **changes)
        host, port = args.host or host, args.port if args.port is not None else port
        if not 1 <= port <= 65535:
            raise ValueError("Invalid port")
        mailer = configured_mailer(args.mail_config or mail_config)
        if args.check_mail:
            mailer.check()
            print("SMTP: подключение и авторизация работают. Письмо не отправлялось.")
            return 0
        app = create_app(settings, mailer)
    except (EOFError, KeyboardInterrupt):
        logging.info("Настройка отменена")
        return 130
    except (ValueError, RuntimeError) as error:
        # These messages describe configuration/paths, not SMTP provider diagnostics.
        logging.error("Настройка сервера: %s", error)
        return 1
    except Exception:
        logging.error(
            "Не удалось подготовить сервер. Проверьте каталог хранения и SMTP-конфигурацию; секреты не выводятся."
        )
        return 1
    print(
        f"{settings.name}: {settings.origin}\nАккаунты и настройки: {settings.directory.resolve()}\nОстановка: Ctrl+C"
    )
    for root in app.state.files.pool.roots.values():
        print("Файлы: " + str(root))
    options = dict(
        host=host,
        port=port,
        ssl_certfile=args.ssl_cert,
        ssl_keyfile=args.ssl_key,
        access_log=False,
        limit_concurrency=128,
        timeout_keep_alive=10,
        timeout_graceful_shutdown=30,
    )
    if args.managed:
        from .control import LocalControl

        server = uvicorn.Server(uvicorn.Config(app, **options))
        app.state.control_factory = lambda: LocalControl(app, server, settings)
        server.run()
    else:
        uvicorn.run(app, **options)
    return 0
