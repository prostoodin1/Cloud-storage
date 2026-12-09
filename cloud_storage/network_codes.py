"""Small versioned invitations. They contain bearer invitations, never passwords or file tokens."""
from __future__ import annotations

import base64
import json
import re

from cloud_storage.core.network_directory import parse_network_code


def pack_code(prefix: str, values: dict[str, str]) -> str:
    raw = json.dumps(values, separators=(',', ':'), sort_keys=True).encode()
    return prefix + '.' + base64.urlsafe_b64encode(raw).decode().rstrip('=')


def unpack_code(code: str, prefix: str, keys: set[str]) -> dict[str, str]:
    if len(code) > 2048 or not code.startswith(prefix + '.'):
        raise ValueError('Приглашение повреждено')
    raw = code[len(prefix) + 1:]
    if not re.fullmatch(r'[A-Za-z0-9_-]+', raw):
        raise ValueError('Приглашение повреждено')
    try:
        values = json.loads(base64.b64decode(raw + '=' * (-len(raw) % 4), altchars=b'-_', validate=True))
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError('Приглашение повреждено') from error
    if not isinstance(values, dict) or set(values) != keys or not all(isinstance(value, str) for value in values.values()):
        raise ValueError('Приглашение повреждено')
    return values


def registration_code(network_code: str, server_id: str, signup_code: str) -> str:
    parse_network_code(network_code)
    if not re.fullmatch(r'[a-f0-9]{32}', server_id) or not re.fullmatch(r'CSA1\.[A-Za-z0-9_-]{43}', signup_code):
        raise ValueError('Неверные данные приглашения аккаунта')
    return pack_code('CSJ1', {'n': network_code, 's': server_id, 'a': signup_code})


def server_code(enrollment: str, network_code: str) -> str:
    network_id, _ = parse_network_code(network_code)
    other_id, _ = parse_network_code(enrollment, 'CSS1')
    if network_id != other_id:
        raise ValueError('Приглашения принадлежат разным сетям')
    return pack_code('CSS2', {'n': network_code, 's': enrollment})


def parse_server_code(code: str) -> tuple[str, str]:
    if code.startswith('CSS1.'):
        parse_network_code(code, 'CSS1')
        return code, ''
    values = unpack_code(code, 'CSS2', {'n', 's'})
    server_code(values['s'], values['n'])
    return values['s'], values['n']
