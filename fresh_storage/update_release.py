"""Offline publisher: generate a signing key and sign an actual release file list."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import quote

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .updates import PRODUCT, UpdateClient, UpdateError, valid_url, version_tuple


def public_key(key):
    return base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )).decode()


def create_key(path):
    key = Ed25519PrivateKey.generate()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    if path.suffix == ".dpapi":
        if os.name != "nt":
            raise UpdateError("Ключ DPAPI создаётся только в Windows")
        import win32crypt

        encoded = win32crypt.CryptProtectData(encoded, "Cloud Storage release signer", None, None, None, 1)
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(encoded)
    return public_key(key)


def load_key(path):
    path = Path(path)
    data = path.read_bytes()
    if path.suffix == ".dpapi":
        if os.name != "nt":
            raise UpdateError("Для подписи нужен Windows-профиль владельца ключа")
        import win32crypt

        data = win32crypt.CryptUnprotectData(data, None, None, None, 1)[1]
    key = serialization.load_pem_private_key(data, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise UpdateError("Требуется ключ Ed25519")
    return key


def sign_release(key_path, version, base_url, files, output):
    version_tuple(version)
    valid_url(base_url)
    key = load_key(key_path)
    entries = []
    for path in map(Path, files):
        digest = hashlib.sha256()
        count = 0
        with path.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                digest.update(block)
                count += len(block)
        entries.append({"name": path.name, "size": count, "sha256": digest.hexdigest(),
                        "url": base_url.rstrip("/") + "/" + quote(path.name)})
    payload = json.dumps({
        "schema": 1, "product": PRODUCT, "channel": "stable", "version": version,
        "files": entries,
    }, ensure_ascii=False, separators=(",", ":")).encode()
    envelope = json.dumps({"payload": base64.b64encode(payload).decode(),
                           "signature": base64.b64encode(key.sign(payload)).decode()}, indent=2).encode()
    # Publisher and client share the exact validation rules.
    UpdateClient(base_url, public_key(key), Path(output).parent).parse(envelope)
    with Path(output).open("xb") as stream:
        stream.write(envelope)
    return public_key(key)


def main():
    parser = argparse.ArgumentParser(description="Подписанные обновления Cloud Storage")
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("keygen", help="Создать приватный ключ вне репозитория")
    create.add_argument("--key", type=Path, required=True)
    sign = actions.add_parser("sign", help="Подписать список готовых файлов релиза")
    sign.add_argument("--key", type=Path, required=True)
    sign.add_argument("--version", required=True)
    sign.add_argument("--base-url", required=True)
    sign.add_argument("--output", type=Path, required=True)
    sign.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "keygen":
            public = create_key(args.key)
        else:
            public = sign_release(args.key, args.version, args.base_url, args.files, args.output)
        print("Публичный ключ для update-source.json: " + public)
    except (OSError, ValueError, UpdateError) as error:
        parser.exit(1, "Не удалось подготовить выпуск: " + type(error).__name__ + "\n")


if __name__ == "__main__":
    main()
