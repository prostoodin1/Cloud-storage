"""One-use owner invitations to create a member account on a selected server."""
from __future__ import annotations

import hashlib
import re
import secrets
import time

from cloud_storage.core.security import InvalidCredential

REGISTRATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS registration_invitations (
 code_hash TEXT PRIMARY KEY, expires INTEGER NOT NULL,
 quota_bytes INTEGER NOT NULL, consumed INTEGER NOT NULL DEFAULT 0);
"""


def invitation_hash(code: str) -> str:
    if not isinstance(code, str) or not re.fullmatch(r'CSA1\.[A-Za-z0-9_-]{43}', code.strip()):
        raise InvalidCredential('Нужно действующее приглашение для создания аккаунта')
    return hashlib.sha256(code.strip().encode()).hexdigest()


class RegistrationInvitations:
    def __init__(self, database):
        self.database = database

    def issue(self, ttl_seconds: int = 86400, quota_gib: int = 1) -> dict:
        code = 'CSA1.' + secrets.token_urlsafe(32)
        expires = int(time.time()) + max(300, min(ttl_seconds, 7 * 86400))
        quota = max(1, min(quota_gib, 10240)) * 1024**3
        with self.database.transaction() as connection:
            connection.execute('DELETE FROM registration_invitations WHERE expires<=? OR consumed=1', (int(time.time()),))
            if connection.execute('SELECT count(*) FROM registration_invitations').fetchone()[0] >= 100:
                raise ValueError('Слишком много действующих приглашений. Дождитесь их использования или истечения')
            connection.execute('INSERT INTO registration_invitations VALUES(?,?,?,0)', (invitation_hash(code), expires, quota))
        return {'code': code, 'expires_at': expires, 'quota_gib': quota // 1024**3}


def consume_registration_invitation(connection, code: str, role: str, quota_bytes: int):
    code_hash = invitation_hash(code)
    row = connection.execute('SELECT * FROM registration_invitations WHERE code_hash=? AND consumed=0 AND expires>?', (code_hash, int(time.time()))).fetchone()
    if row is None:
        raise InvalidCredential('Приглашение использовано или истекло. Попросите владельца выдать новое')
    if role != 'member' or quota_bytes != row['quota_bytes']:
        raise InvalidCredential('Приглашение не разрешает эти права аккаунта')
    changed = connection.execute('UPDATE registration_invitations SET consumed=1 WHERE code_hash=? AND consumed=0', (code_hash,))
    if changed.rowcount != 1:
        raise InvalidCredential('Приглашение уже использовано')
