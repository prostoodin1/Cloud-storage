from __future__ import annotations

import base64
import hashlib
import hmac
import json
import struct
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


def b64(value: bytes):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def unb64(value: str):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def totp(secret: str, step: int):
    raw = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = raw[-1] & 15
    return f"{(struct.unpack('>I', raw[offset : offset + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


class SigningKey:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            raw = Ed25519PrivateKey.generate().private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            try:
                with path.open("xb") as f:
                    f.write(raw)
                path.chmod(0o600)
            except FileExistsError:
                pass
        self.key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        self.public = b64(
            self.key.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
        )

    def sign(self, body: dict):
        raw = b64(json.dumps(body, separators=(",", ":"), sort_keys=True).encode())
        return raw + "." + b64(self.key.sign(raw.encode()))


def verify_ticket(value: str, public_key: str, issuer: str, audience: str, at: int):
    if len(value) > 8192:
        raise ValueError("Invalid ticket")
    raw, signature = value.split(".")
    Ed25519PublicKey.from_public_bytes(unb64(public_key)).verify(unb64(signature), raw.encode())
    body = json.loads(unb64(raw))
    if (
        body.get("iss") != issuer
        or body.get("aud") != audience
        or body.get("purpose") != "storage-session"
    ):
        raise ValueError("Wrong ticket audience or issuer")
    if (
        not isinstance(body.get("exp"), int)
        or not at < body["exp"] <= at + 900
        or body.get("iat", at + 1) > at + 30
    ):
        raise ValueError("Expired ticket")
    return body


def verify_statement(value: str, public_key: str):
    if len(value) > 8192:
        raise ValueError("Statement too large")
    raw, signature = value.split(".")
    Ed25519PublicKey.from_public_bytes(unb64(public_key)).verify(unb64(signature), raw.encode())
    return json.loads(unb64(raw))
