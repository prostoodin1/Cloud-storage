"""Generate private operator configuration for our pinned zrok2 deployment."""

import argparse
import json
import os
import re
import secrets
from pathlib import Path


def initialize(folder, domain):
    domain = domain.lower().strip().rstrip(".")
    labels = domain.split(".")
    if (
        len(labels) < 2
        or len(domain) > 200
        or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
    ):
        raise ValueError("Укажите DNS-зону, например share.example.com; без протокола и порта")
    folder = Path(folder)
    required = [
        "compose.yml",
        "entrypoint-init.bash",
        "compose.caddy.yml",
        "compose.public.yml",
        "compose.pinned.json",
        "Caddyfile.public",
    ]
    if not all((folder / name).is_file() for name in required):
        raise ValueError("Укажите каталог selfhost/zrok2 с подготовленными шаблонами")
    path = folder / ".env"
    if path.exists():
        raise ValueError("Конфигурация уже существует. Секреты и идентичности не заменялись")
    values = {
        "ZROK2_DNS_ZONE": domain,
        "ZROK2_ADMIN_TOKEN": secrets.token_hex(32),
        "ZITI_PWD": secrets.token_hex(32),
        "ZROK2_DB_PASSWORD": secrets.token_hex(32),
        "ZROK2_AMQP_PASSWORD": secrets.token_hex(32),
        "ZROK2_INFLUX_TOKEN": secrets.token_hex(32),
        "ZROK2_METRICS_ENABLED": "false",
        "CADDY_DNS_PLUGIN": "cloudflare",
        "CADDY_DNS_PLUGIN_TOKEN": "SET_LOCALLY",
        "COMPOSE_PROJECT_NAME": "cloud-storage-zrok2",
    }
    with os.fdopen(
        os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
        "w",
        encoding="utf-8",
        newline="\n",
    ) as stream:
        stream.write("# Private operator configuration. Do not send this file to chat or Git.\n")
        stream.write("\n".join(k + "=" + v for k, v in values.items()) + "\n")
    # Public endpoint information is deliberately separate from operator secrets.
    public = {
        "format": 1,
        "api": "https://zrok2." + domain,
        "namespace": "public",
        "hosted_service": False,
        "required_public_tcp_ports": [443, 1280, 3022],
        "status": "not_externally_verified",
    }
    (folder / "client-network.json").write_text(
        json.dumps(public, indent=2) + "\n", encoding="utf-8"
    )
    return public


def main():
    parser = argparse.ArgumentParser(description="Подготовить собственный публичный zrok2")
    parser.add_argument("--directory", type=Path, default=Path("selfhost/zrok2"))
    parser.add_argument("--domain", required=True)
    args = parser.parse_args()
    public = initialize(args.directory, args.domain)
    print(
        "Секреты созданы локально, в вывод не включены. Впишите DNS-токен только в приватный .env."
    )
    print("API после развёртывания: " + public["api"])
    print("Публичная доступность ещё не проверена. Нужны DNS и входящие TCP 443, 1280, 3022.")


if __name__ == "__main__":
    main()
