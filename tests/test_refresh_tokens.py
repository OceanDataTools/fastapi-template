"""Login sessions and refresh-token rotation (issue #68)."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from sqlalchemy import select, update

from app.config import settings
from app.db.auth import hash_refresh_token
from app.db.users import update_user
from app.models import RefreshToken, User
from app.scripts import users as cli

PASSWORD = "session-pass"
LOGIN = "/api/v1/auth/token"
REFRESH = "/api/v1/auth/refresh"


async def _make_user(session, roles=("user",)):
    username = f"rt_{uuid.uuid4().hex[:8]}"
    await cli.add_user(
        session,
        username=username,
        email=f"{username}@test.example",
        password=PASSWORD,
        roles=list(roles),
    )
    return username


async def _login(client, username):
    client.cookies.clear()
    resp = await client.post(LOGIN, data={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    token = resp.cookies.get("refresh_token")
    client.cookies.clear()
    return resp, token


async def _refresh(client, token):
    """POST /auth/refresh with exactly this cookie; nothing kept in the jar."""
    client.cookies.clear()
    client.cookies.set("refresh_token", token)
    resp = await client.post(REFRESH)
    client.cookies.clear()
    return resp


def _roles(resp) -> list:
    claims = jwt.decode(
        resp.json()["access_token"], settings.secret_key, algorithms=["HS256"]
    )
    return claims["roles"]


async def _rows(session, username):
    session.expire_all()
    user = await session.scalar(select(User).where(User.username == username))
    result = await session.execute(
        select(RefreshToken).where(RefreshToken.user_id == str(user.id))
    )
    return result.scalars().all()


async def _age_rotation(session, token, seconds):
    """Pretend ``token`` was rotated ``seconds`` ago."""
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.token_hash == hash_refresh_token(token))
        .values(rotated_at=datetime.now(timezone.utc) - timedelta(seconds=seconds))
    )
    await session.commit()


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_returns_no_refresh_token_in_body(db_session, client):
    username = await _make_user(db_session)
    resp, token = await _login(client, username)
    assert set(resp.json()) == {"access_token", "token_type"}
    assert token
    cookie = resp.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie


@pytest.mark.asyncio
async def test_two_logins_in_the_same_second(db_session, client):
    # Used to return 500: both logins minted the same refresh JWT.
    username = await _make_user(db_session)
    _, first = await _login(client, username)
    _, second = await _login(client, username)
    assert first != second
    assert len(await _rows(db_session, username)) == 2


@pytest.mark.asyncio
async def test_only_the_hash_is_stored(db_session, client):
    username = await _make_user(db_session)
    _, token = await _login(client, username)
    [row] = await _rows(db_session, username)
    assert row.token_hash == hash_refresh_token(token)
    assert token not in row.token_hash


# ---------------------------------------------------------------------------
# Refresh
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_rotates_and_returns_no_refresh_token_in_body(db_session, client):
    username = await _make_user(db_session)
    _, token = await _login(client, username)

    resp = await _refresh(client, token)
    assert resp.status_code == 200, resp.text
    assert set(resp.json()) == {"access_token", "token_type"}
    new = resp.cookies.get("refresh_token")
    assert new and new != token

    me = await client.get(
        "/api/v1/profile",
        headers={"Authorization": f"Bearer {resp.json()['access_token']}"},
    )
    assert me.status_code == 200, me.text
    assert me.json()["username"] == username
    assert me.json()["full_name"] is None  # used to be a 500

    # The new token works in turn.
    assert (await _refresh(client, new)).status_code == 200


@pytest.mark.asyncio
async def test_session_keeps_its_original_expiry(db_session, client):
    username = await _make_user(db_session)
    _, token = await _login(client, username)
    [original] = await _rows(db_session, username)

    resp = await _refresh(client, token)
    rows = await _rows(db_session, username)
    assert len(rows) == 2
    assert {r.expires_at for r in rows} == {original.expires_at}

    max_age = int(resp.headers["set-cookie"].split("Max-Age=")[1].split(";")[0])
    assert max_age <= settings.refresh_token_expire_days * 86400


@pytest.mark.asyncio
async def test_expired_session_is_refused(db_session, client):
    username = await _make_user(db_session)
    _, token = await _login(client, username)
    await db_session.execute(
        update(RefreshToken)
        .where(RefreshToken.token_hash == hash_refresh_token(token))
        .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    )
    await db_session.commit()

    resp = await _refresh(client, token)
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Refresh token expired"


@pytest.mark.asyncio
async def test_unknown_token_is_refused_and_cookie_cleared(client):
    resp = await _refresh(client, "not-a-real-token")
    assert resp.status_code == 401
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith("refresh_token=") and "Max-Age=0" in cookie


@pytest.mark.asyncio
async def test_missing_cookie_is_refused(client):
    client.cookies.clear()
    resp = await client.post(REFRESH)
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# The user is read from the database
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_uses_current_roles(db_session, client):
    username = await _make_user(db_session, roles=("user",))
    resp, token = await _login(client, username)
    assert _roles(resp) == ["user"]

    user = await db_session.scalar(select(User).where(User.username == username))
    await update_user(db_session, user_id=user.id, roles=["user", "admin"])

    resp = await _refresh(client, token)
    assert resp.status_code == 200
    assert sorted(_roles(resp)) == ["admin", "user"]


@pytest.mark.asyncio
async def test_refresh_refused_for_disabled_user(db_session, client):
    username = await _make_user(db_session)
    _, token = await _login(client, username)
    # Disable directly, without the command-line tool's token revocation.
    await db_session.execute(
        update(User).where(User.username == username).values(disabled=True)
    )
    await db_session.commit()

    resp = await _refresh(client, token)
    assert resp.status_code == 401
    assert await _rows(db_session, username) == []


@pytest.mark.asyncio
async def test_refresh_refused_for_deleted_user(db_session, client):
    username = await _make_user(db_session)
    _, token = await _login(client, username)
    user = await db_session.scalar(select(User).where(User.username == username))
    await db_session.delete(user)
    await db_session.commit()

    assert (await _refresh(client, token)).status_code == 401


# ---------------------------------------------------------------------------
# Reuse detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reuse_after_grace_period_revokes_every_session(db_session, client):
    username = await _make_user(db_session)
    _, other_device = await _login(client, username)
    _, token = await _login(client, username)
    new = (await _refresh(client, token)).cookies.get("refresh_token")

    await _age_rotation(db_session, token, settings.refresh_reuse_grace_seconds + 5)
    resp = await _refresh(client, token)
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Refresh token reuse detected"

    assert await _rows(db_session, username) == []
    assert (await _refresh(client, new)).status_code == 401
    assert (await _refresh(client, other_device)).status_code == 401


@pytest.mark.asyncio
async def test_reuse_within_grace_period_gets_the_same_successor(db_session, client):
    username = await _make_user(db_session)
    _, token = await _login(client, username)

    first = await _refresh(client, token)
    second = await _refresh(client, token)
    assert first.status_code == second.status_code == 200
    assert first.cookies.get("refresh_token") == second.cookies.get("refresh_token")
    # Nothing revoked: the old row (rotated) and its successor.
    assert len(await _rows(db_session, username)) == 2


@pytest.mark.asyncio
async def test_concurrent_refreshes_agree(db_session, client):
    username = await _make_user(db_session)
    _, token = await _login(client, username)

    async def once():
        return await client.post(REFRESH, headers={"Cookie": f"refresh_token={token}"})

    client.cookies.clear()
    results = await asyncio.gather(*(once() for _ in range(3)))
    assert [r.status_code for r in results] == [200, 200, 200]
    assert len({r.cookies.get("refresh_token") for r in results}) == 1


@pytest.mark.asyncio
async def test_grace_follows_a_successor_that_was_rotated_too(db_session, client):
    username = await _make_user(db_session)
    _, token = await _login(client, username)
    second = (await _refresh(client, token)).cookies.get("refresh_token")
    third = (await _refresh(client, second)).cookies.get("refresh_token")

    resp = await _refresh(client, token)
    assert resp.status_code == 200
    assert resp.cookies.get("refresh_token") == third


@pytest.mark.asyncio
async def test_logout_revokes_the_token(db_session, client):
    username = await _make_user(db_session)
    _, token = await _login(client, username)
    client.cookies.set("refresh_token", token)
    assert (await client.post("/api/v1/auth/logout")).status_code == 200
    client.cookies.clear()
    assert (await _refresh(client, token)).status_code == 401
