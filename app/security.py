"""Password hashing and bearer tokens, using only the standard library.

Passwords: scrypt (memory-hard KDF) with a random 16-byte salt per user.
Tokens: 32 random bytes, shown to the user once; the DB stores only sha256(token).
"""

import base64
import hashlib
import hmac
import secrets
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import utcnow
from app.models import ApiToken, User

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1
TOKEN_PREFIX = "tg_"


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        _, n, r, p, salt_b64, digest_b64 = stored.split("$")
        salt, expected = base64.b64decode(salt_b64), base64.b64decode(digest_b64)
        actual = hashlib.scrypt(password.encode(), salt=salt, n=int(n), r=int(r), p=int(p), dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)  # constant-time compare


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def issue_token(db: AsyncSession, user: User, kind: str, *, days: int | None, label: str = "") -> str:
    """Create a token, store its hash, return the raw token (the only time it exists in clear)."""
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    db.add(
        ApiToken(
            user_id=user.id,
            token_hash=hash_token(raw),
            kind=kind,
            label=label,
            expires_at=utcnow() + timedelta(days=days) if days else None,
        )
    )
    await db.flush()
    return raw


async def user_for_token(db: AsyncSession, raw: str | None) -> User | None:
    """Resolve a raw bearer/cookie token to its user, or None if unknown/expired/revoked."""
    if not raw or not raw.startswith(TOKEN_PREFIX):
        return None
    row = (
        await db.execute(select(ApiToken, User).join(User).where(ApiToken.token_hash == hash_token(raw)))
    ).first()
    if row is None:
        return None
    token, user = row
    if token.revoked_at is not None or (token.expires_at is not None and token.expires_at < utcnow()):
        return None
    return user


async def revoke_token(db: AsyncSession, raw: str) -> None:
    await db.execute(update(ApiToken).where(ApiToken.token_hash == hash_token(raw)).values(revoked_at=utcnow()))
