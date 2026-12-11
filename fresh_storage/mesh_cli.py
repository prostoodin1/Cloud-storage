"""Enrollment and diagnostics for the experimental member network."""

import argparse
import asyncio
import json
from pathlib import Path

from .control import atomic_json
from .database import Database
from .membership import EnrollmentAuthority
from .mesh import Endpoint, MeshNode, create_authority, issue_member
from .profile import load_profile, stored_path
from .volumes import VolumePool


async def run(args):
    authority = EnrollmentAuthority(args.authority) if args.action == "bootstrap" else None
    node = MeshNode(args.member / "network.json", enrollment=authority)
    await node.start()
    try:
        if args.action in {"relay", "bootstrap"}:
            print(json.dumps(node.snapshot(), ensure_ascii=False), flush=True)
            await asyncio.Event().wait()
        else:
            direct = (
                Endpoint(args.owner, args.direct_host, args.direct_port)
                if args.direct_host
                else None
            )
            while True:
                connection, listener = None, None
                try:
                    connection, route = await node.open_owner(args.owner, direct)
                    listener = await connection.forward_local_port(
                        "127.0.0.1", args.port, "cloud-storage", 80
                    )
                    print(
                        f"Локальный порт {listener.get_port()} → владелец {args.owner}; маршрут {route}. Авторизация Cloud Storage остаётся обязательной.",
                        flush=True,
                    )
                    await connection.wait_closed()
                except (OSError, ConnectionError) as error:
                    print("Ожидаю маршрут: " + type(error).__name__, flush=True)
                finally:
                    if listener:
                        listener.close()
                        await listener.wait_closed()
                    if connection:
                        connection.close()
                        await connection.wait_closed()
                await asyncio.sleep(1)
    finally:
        await node.close()


def main():
    parser = argparse.ArgumentParser(
        description="Cloud Storage — экспериментальная сеть участников"
    )
    commands = parser.add_subparsers(dest="action", required=True)
    init = commands.add_parser("init")
    init.add_argument("--authority", type=Path, required=True)
    issue = commands.add_parser("issue")
    issue.add_argument("--authority", type=Path, required=True)
    issue.add_argument("--member", type=Path, required=True)
    attach = commands.add_parser("attach")
    attach.add_argument("--config", type=Path, required=True)
    attach.add_argument("--member", type=Path, required=True)
    bootstrap = commands.add_parser(
        "bootstrap", help="Начальный узел с автоматической регистрацией установок"
    )
    bootstrap.add_argument("--authority", type=Path, required=True)
    bootstrap.add_argument("--member", type=Path, required=True)
    bootstrap.add_argument("--public-host", required=True)
    bootstrap.add_argument("--host", default="0.0.0.0")
    bootstrap.add_argument("--port", type=int, default=2222)
    bootstrap.add_argument("--directory", type=Path, required=True)
    for action in ("relay", "connect"):
        sub = commands.add_parser(action)
        sub.add_argument("--member", type=Path, required=True)
        if action == "connect":
            sub.add_argument("--owner", required=True)
            sub.add_argument("--port", type=int, default=8899)
            sub.add_argument("--direct-host")
            sub.add_argument("--direct-port", type=int, default=443)
    args = parser.parse_args()
    if args.action == "bootstrap":
        if not (args.authority / "authority.key").exists():
            create_authority(args.authority)
        config = args.member / "network.json"
        if not config.exists():
            issue_member(args.authority, args.member)
        value = json.loads(config.read_text(encoding="utf-8"))
        endpoint = Endpoint.parse({"id": value["id"], "host": args.public_host, "port": args.port})
        value.update(
            listen_host=args.host,
            listen_port=args.port,
            advertise=vars(endpoint),
            virtual_helpers=True,
        )
        atomic_json(config, value)
        atomic_json(
            args.directory,
            {
                "format": 1,
                "authority": (args.authority / "authority.pub").read_text(),
                "seeds": [vars(endpoint)],
            },
        )
        try:
            asyncio.run(run(args))
        except KeyboardInterrupt:
            pass
    elif args.action == "init":
        create_authority(args.authority)
    elif args.action == "issue":
        print(issue_member(args.authority, args.member))
    elif args.action == "attach":
        config = args.config.resolve()
        member = args.member.resolve() / "network.json"
        settings, *_ = load_profile(config)
        MeshNode(member)  # Validate the bundle before changing the profile.
        database = Database(settings.directory / ".server" / "storage.sqlite3")
        with VolumePool(settings.directory, settings.storage_directories, database).leases():
            value = json.loads(config.read_text(encoding="utf-8-sig"))
            value["mesh_config"] = stored_path(member, config.parent)
            atomic_json(config, value)
    else:
        try:
            asyncio.run(run(args))
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
