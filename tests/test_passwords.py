"""Password limits and disabled accounts (issue #71).

bcrypt only uses the first 72 bytes of a password, and bcrypt 5 raises
ValueError for anything longer, so every path that sets a password rejects
more than 72 bytes of UTF-8, and login treats such a password as wrong.
"""

import io
import uuid

import pytest

from app.db.users import get_user_by_username
from app.scripts import users as cli
from app.utils import (
    MAX_PASSWORD_BYTES,
    get_password_hash,
    password_problem,
    verify_password,
)

SMTP = {"smtp_host": "mail.example", "email_from": "noreply@example.org"}

# "é" is 2 bytes in UTF-8: 37 of them are 74 bytes but only 37 characters, so
# a character count alone would let them through.
TOO_LONG = "é" * 37
LONGEST = "é" * 36  # exactly 72 bytes


def test_examples_are_the_sizes_they_claim():
    assert len(TOO_LONG.encode()) > MAX_PASSWORD_BYTES
    assert len(LONGEST.encode()) == MAX_PASSWORD_BYTES


def test_password_problem():
    assert password_problem("long-enough") is None
    assert password_problem(LONGEST) is None
    assert "at least 8" in password_problem("short")
    assert "at most 72 bytes" in password_problem(TOO_LONG)


def test_hash_and_verify_at_the_limit():
    hashed = get_password_hash(LONGEST)
    assert verify_password(LONGEST, hashed)
    assert not verify_password("é" * 35, hashed)


def test_verify_rejects_too_long_without_raising():
    hashed = get_password_hash(LONGEST)
    # Under bcrypt 4 this would match (only the first 72 bytes count); under
    # bcrypt 5 it would raise. Either way it must simply be wrong.
    assert verify_password(LONGEST + "x", hashed) is False


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


async def _user_and_token(db_session, client, password="original-pass"):
    username = f"pw_{uuid.uuid4().hex[:8]}"
    await cli.add_user(
        db_session,
        username=username,
        email=f"{username}@test.example",
        password=password,
        roles=["user"],
    )
    resp = await client.post(
        "/api/v1/auth/token", data={"username": username, "password": password}
    )
    assert resp.status_code == 200
    return username, {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.mark.asyncio
async def test_login_with_too_long_password_is_401(db_session, client):
    username, _ = await _user_and_token(db_session, client)
    resp = await client.post(
        "/api/v1/auth/token", data={"username": username, "password": TOO_LONG}
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_register_rejects_too_long_and_accepts_the_limit(client_with):
    client = await client_with(allow_self_register=True)
    for password, expected in ((TOO_LONG, 422), (LONGEST, 201)):
        username = f"pw_{uuid.uuid4().hex[:8]}"
        resp = await client.post(
            "/api/v1/auth/register",
            json={
                "username": username,
                "email": f"{username}@test.example",
                "password": password,
            },
        )
        assert resp.status_code == expected, resp.text
    login = await client.post(
        "/api/v1/auth/token", data={"username": username, "password": LONGEST}
    )
    assert login.status_code == 200


@pytest.mark.asyncio
async def test_register_rejects_short_password(client_with):
    client = await client_with(allow_self_register=True)
    resp = await client.post(
        "/api/v1/auth/register",
        json={"username": "pw_short", "email": "pw_short@x.org", "password": "short"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_reset_password_rejects_too_long(client_with):
    client = await client_with(allow_password_reset=True, **SMTP)
    resp = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": "irrelevant", "new_password": TOO_LONG},
    )
    assert resp.status_code == 422
    assert "72 bytes" in resp.text


@pytest.mark.asyncio
async def test_change_password_rejects_too_long(db_session, client):
    _, headers = await _user_and_token(db_session, client)
    resp = await client.post(
        "/api/v1/profile/change-password",
        headers=headers,
        json={"current_password": "original-pass", "new_password": TOO_LONG},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_profile_update_does_not_take_a_password(db_session, client):
    username, headers = await _user_and_token(db_session, client)
    resp = await client.patch(
        "/api/v1/profile", headers=headers, json={"password": "new-password-1"}
    )
    assert resp.status_code == 422
    # The old password still works. (Checked on the stored hash: a second
    # login in the same second would mint an identical refresh token, #68.)
    user = await get_user_by_username(db_session, username)
    await db_session.refresh(user)
    assert verify_password("original-pass", user.hashed_password)


@pytest.mark.asyncio
async def test_disabled_user_gets_403(db_session, client):
    username, headers = await _user_and_token(db_session, client)
    await cli.set_disabled(db_session, username, True)
    resp = await client.get("/api/v1/profile", headers=headers)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "User is disabled"


# ---------------------------------------------------------------------------
# Command-line tool
# ---------------------------------------------------------------------------


def test_cli_rejects_too_long(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(TOO_LONG + "\n"))
    with pytest.raises(cli.CommandError, match="72 bytes"):
        cli.read_password(from_stdin=True)


def test_cli_main_exits_1_for_too_long(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(TOO_LONG + "\n"))
    code = cli.main(["reset-password", "admin", "--password-stdin"])
    assert code == 1
    assert "72 bytes" in capsys.readouterr().err
