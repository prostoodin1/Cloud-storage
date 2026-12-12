import argparse
import logging
from dataclasses import replace
from pathlib import Path

import uvicorn

from . import __version__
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
    actions.add_argument(
        "--setup-zrok",
        action="store_true",
        help="Открыть терминальную панель сразу на настройках zrok2",
    )
    actions.add_argument(
        "--check-update", action="store_true", help="Проверить обновления без открытия панели"
    )
    actions.add_argument(
        "--check-interface",
        action="store_true",
        help="Проверить компоненты панели без открытия окна",
    )
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--update-probe", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    parser.add_argument(
        "--publish-free", action="store_true", help="Временный публичный HTTPS через localhost.run"
    )
    parser.add_argument(
        "--publish-zrok",
        action="store_true",
        help="Постоянный публичный адрес через настроенный zrok2",
    )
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
    tunnel = None
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"
    )
    try:
        if args.check_interface:
            from .tui import verify_interface

            verify_interface()
            return 0
        if args.check_update:
            import json

            from .updates import UpdateClient

            client = UpdateClient.from_config(args.config or Path("server.json"))
            if client is None:
                raise ValueError("Канал обновлений не настроен")
            release = client.check()
            print(
                json.dumps(
                    {"installed": __version__, "available": release.version if release else None}
                )
            )
            return 0
        if args.tui or args.setup_zrok:
            from .tui import launch

            launch(
                args.config or Path("server.json"),
                args.mail_config.resolve() if args.mail_config else None,
                initial_tab="zrok" if args.setup_zrok else "home",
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
        from .network_client import NetworkClient

        if NetworkClient(settings.directory).binding_path.exists() and not args.check_mail:

            class CentralMailer:
                def send(self, *args):
                    raise RuntimeError(
                        "Используйте вход и восстановление через общий сайт Cloud Storage"
                    )

            mailer = CentralMailer()
            settings = replace(settings, signup=False)
        else:
            mailer = configured_mailer(args.mail_config or mail_config)
        if args.check_mail:
            mailer.check()
            print("SMTP: подключение и авторизация работают. Письмо не отправлялось.")
            return 0
        from .zrok import ZrokConfig, ZrokTunnel

        zrok_enabled = args.publish_zrok or (
            ZrokConfig(settings.directory).read()["enabled"] and not args.publish_free
        )
        if args.publish_free and args.publish_zrok:
            raise ValueError("Выберите один публичный канал")
        if zrok_enabled:
            if host != "127.0.0.1" or args.ssl_cert or args.ssl_key:
                raise ValueError("zrok2 публикует только локальный HTTP на 127.0.0.1")
            import socket

            with socket.socket() as probe:
                probe.bind((host, port))
            tunnel = ZrokTunnel(settings.directory, port)
            origin_path = settings.directory / ".server" / "zrok2" / "last-origin.json"
            import json

            from .control import atomic_json
            from .tunnel import invalidate_sessions

            previous = json.loads(origin_path.read_text()) if origin_path.exists() else {}
            if previous.get("url") != tunnel.url:
                invalidate_sessions(settings)
                atomic_json(origin_path, {"url": tunnel.url})
            settings = replace(settings, public_url=tunnel.url)
        if args.publish_free:
            if not args.config or host != "127.0.0.1" or args.ssl_cert or args.ssl_key:
                raise ValueError("Бесплатный канал требует --config и локальный HTTP на 127.0.0.1")
            import socket

            from .tunnel import FreeTunnel, invalidate_sessions

            with socket.socket() as probe:
                probe.bind((host, port))
            invalidate_sessions(settings)
            tunnel = FreeTunnel(settings.directory, port)
            settings = replace(settings, public_url=tunnel.url)
        app = create_app(settings, mailer)
        if args.update_probe:
            if not args.managed:
                raise ValueError("Проверка обновления требует управления сервером")
            app.state.update_gate.pause(True)
            app.state.update_probe = True
        if settings.mesh_config:
            if host != "127.0.0.1":
                raise ValueError("Участник сети использует локальный HTTP на 127.0.0.1")
            from .mesh import MeshNode

            app.state.mesh_node = MeshNode(settings.mesh_config, port)
        elif host == "127.0.0.1":
            from .membership import AutomaticMesh

            app.state.mesh_node = AutomaticMesh(
                settings.directory / ".server" / "network", settings.mesh_network, port
            )
        if tunnel:
            app.state.public_tunnel = tunnel
    except (EOFError, KeyboardInterrupt):
        if tunnel:
            tunnel.close()
            if getattr(tunnel, "temporary", True):
                invalidate_sessions(settings)
        logging.info("Настройка отменена")
        return 130
    except (ValueError, RuntimeError) as error:
        if tunnel:
            tunnel.close()
            from .tunnel import invalidate_sessions

            if getattr(tunnel, "temporary", True):
                invalidate_sessions(settings)
        # These messages describe configuration/paths, not SMTP provider diagnostics.
        logging.error("Настройка сервера: %s", error)
        return 1
    except Exception as error:
        if tunnel:
            tunnel.close()
            from .tunnel import invalidate_sessions

            if getattr(tunnel, "temporary", True):
                invalidate_sessions(settings)
        if args.tui or args.setup_zrok or args.check_interface:
            logging.error(
                "Не удалось открыть панель. Проверьте целостность установки (%s).",
                type(error).__name__,
            )
        else:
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
    if args.managed or tunnel:
        from .control import LocalControl

        server = uvicorn.Server(uvicorn.Config(app, **options))
        app.state.control_factory = lambda: LocalControl(app, server, settings)
        if tunnel:
            tunnel.watch(server)
        try:
            server.run()
        finally:
            if tunnel:
                tunnel.close()
                from .tunnel import invalidate_sessions

                if getattr(tunnel, "temporary", True):
                    invalidate_sessions(settings)
    else:
        uvicorn.run(app, **options)
    return 0
