"""Refresh tokens: storage, rotation and reuse detection.

A refresh token is a random string sent only in an HttpOnly cookie; the
database keeps its SHA-256 (``token_hash``), never the token itself.

Every refresh rotates the token. The successor is derived from the old token
with an HMAC keyed by SECRET_KEY, so a second refresh with the same old token
within ``REFRESH_REUSE_GRACE_SECONDS`` (two tabs refreshing at once) gets the
same successor instead of looking like theft. Presenting a rotated-away token
after the grace period means it was probably copied: every refresh token of
that user is revoked.

The old row is kept, marked ``rotated_at``, until the session's
``expires_at``, so that reuse can be recognised. Expired rows are deleted
whenever the user logs in.
"""

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import RefreshToken

# How many successors to follow when a grace-period refresh finds that the
# successor has itself already been rotated (several tabs at once).
_MAX_GRACE_HOPS = 5


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_refresh_token() -> str:
    return secrets.token_urlsafe(32)


def successor_of(token: str) -> str:
    """The token that replaces ``token`` when it is rotated (deterministic)."""
    digest = hmac.new(
        settings.secret_key.encode(), b"refresh-rotate:" + token.encode(), "sha256"
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _aware(value: datetime) -> datetime:
    # SQLite returns naive datetimes; they are stored as UTC.
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def create_refresh_token(
    session: AsyncSession, token: str, user_id: str | UUID, expires_at: datetime
) -> RefreshToken:
    rt = RefreshToken(
        token_hash=hash_refresh_token(str(token)),
        user_id=str(user_id),
        issued_at=datetime.now(timezone.utc),
        expires_at=expires_at,
    )
    session.add(rt)
    await session.commit()
    return rt


async def get_refresh_token(session: AsyncSession, token: str) -> RefreshToken | None:
    result = await session.execute(
        select(RefreshToken).where(
            RefreshToken.token_hash == hash_refresh_token(str(token))
        )
    )
    return result.scalars().first()


async def revoke_refresh_token(
    session: AsyncSession, token: str | None = None, user_id: str | UUID | None = None
) -> bool:
    """Revoke a single token or all tokens for a user.

    Either `token` or `user_id` must be provided.
    """
    if token is not None:
        stmt = delete(RefreshToken).where(
            RefreshToken.token_hash == hash_refresh_token(str(token))
        )
    elif user_id is not None:
        stmt = delete(RefreshToken).where(RefreshToken.user_id == str(user_id))
    else:
        return False
    await session.execute(stmt)
    await session.commit()
    return True


async def delete_expired_refresh_tokens(
    session: AsyncSession, user_id: str | UUID
) -> None:
    await session.execute(
        delete(RefreshToken).where(
            RefreshToken.user_id == str(user_id),
            RefreshToken.expires_at < datetime.now(timezone.utc),
        )
    )
    await session.commit()


@dataclass
class Rotation:
    """The outcome of presenting a refresh token."""

    user_id: Optional[str] = None  # whose session this is
    token: Optional[str] = None  # the refresh token to send back
    expires_at: Optional[datetime] = None  # when the session ends
    error: Optional[str] = None  # why it was refused; None when accepted


async def rotate_refresh_token(session: AsyncSession, token: str) -> Rotation:
    """Exchange a refresh token for its successor.

    Refuses unknown and expired tokens. A token rotated away more than the
    grace period ago revokes all of its user's tokens.
    """
    now = datetime.now(timezone.utc)
    rt = await get_refresh_token(session, token)
    if rt is None:
        return Rotation(error="Token revoked or invalid")

    user_id = str(rt.user_id)
    expires_at = _aware(rt.expires_at)
    if expires_at <= now:
        await revoke_refresh_token(session, token=token)
        return Rotation(error="Refresh token expired")

    if rt.rotated_at is None:
        # Claim the rotation. The condition makes concurrent refreshes safe:
        # only one of them updates the row; the others take the grace path.
        claimed = await session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.token_hash == rt.token_hash,
                RefreshToken.rotated_at.is_(None),
            )
            .values(rotated_at=now)
            .execution_options(synchronize_session=False)
        )
        if getattr(claimed, "rowcount", 0) == 1:
            successor = successor_of(token)
            session.add(
                RefreshToken(
                    token_hash=hash_refresh_token(successor),
                    user_id=user_id,
                    issued_at=now,
                    expires_at=expires_at,
                )
            )
            await session.commit()
            return Rotation(user_id=user_id, token=successor, expires_at=expires_at)
        await session.rollback()
        await session.refresh(rt)

    # Already rotated: either a concurrent refresh (within the grace period)
    # or a copied token being replayed.
    grace = timedelta(seconds=settings.refresh_reuse_grace_seconds)
    rotated_at = _aware(rt.rotated_at) if rt.rotated_at else now
    if now - rotated_at > grace:
        await revoke_refresh_token(session, user_id=user_id)
        return Rotation(user_id=user_id, error="Refresh token reuse detected")

    # Hand back the current successor, following the chain if a concurrent
    # refresh has already rotated that one too.
    current = token
    for _ in range(_MAX_GRACE_HOPS):
        current = successor_of(current)
        nxt = await get_refresh_token(session, current)
        if nxt is None:
            break  # revoked meanwhile (logout, or reuse detected)
        if nxt.rotated_at is None:
            return Rotation(user_id=user_id, token=current, expires_at=expires_at)
        if now - _aware(nxt.rotated_at) > grace:
            break
    return Rotation(error="Token revoked or invalid")
