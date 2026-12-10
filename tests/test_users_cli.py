"""Tests for the command-line account tool (app/scripts/users.py) and for the
initial migration no longer creating a default admin/admin account.

The test database is shared by the whole run and other tests log in as
admin/adminpass, so every test here works on its own uniquely named user.
"""

import asyncio
import io
import sqlite3
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from app.config import settings
from app.db.auth import create_refresh_token
from app.db.users import get_user_by_username
from app.models import RefreshToken
from app.scripts import users as cli
from app.utils import verify_password

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _name() -> str:
    return f"cli_{uuid.uuid4().hex[:8]}"


async def _make_user(session, password="original-pass", roles=("user",)):
    username = _name()
    await cli.add_user(
        session,
        username=username,
        email=f"{username}@test.example",
        password=password,
        roles=list(roles),
    )
    return username


async def _give_refresh_token(session, user_id) -> None:
    expires = datetime.now(timezone.utc) + timedelta(days=7)
    await create_refresh_token(session, f"tok-{uuid.uuid4()}", user_id, expires)


async def _refresh_token_count(session, user_id) -> int:
    result = await session.execute(
        select(RefreshToken).where(RefreshToken.user_id == user_id)
    )
    return len(result.scalars().all())


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reset_password_changes_login(db_session, client):
    username = await _make_user(db_session)

    await cli.reset_password(db_session, username, "brand-new-pass")

    old = await client.post(
        "/api/v1/auth/token", data={"username": username, "password": "original-pass"}
    )
    new = await client.post(
        "/api/v1/auth/token", data={"username": username, "password": "brand-new-pass"}
    )
    assert old.status_code == 401
    assert new.status_code == 200


@pytest.mark.asyncio
async def test_reset_password_revokes_refresh_tokens(db_session):
    username = await _make_user(db_session)
    user = await get_user_by_username(db_session, username)
    await _give_refresh_token(db_session, user.id)
    assert await _refresh_token_count(db_session, user.id) == 1

    await cli.reset_password(db_session, username, "brand-new-pass")
    assert await _refresh_token_count(db_session, user.id) == 0


@pytest.mark.asyncio
async def test_reset_password_unknown_user(db_session):
    with pytest.raises(cli.CommandError, match="No user named"):
        await cli.reset_password(db_session, "nobody-here", "brand-new-pass")


@pytest.mark.asyncio
async def test_create_uses_api_hashing_and_roles(db_session):
    username = await _make_user(db_session, password="secret-pass", roles=("admin",))
    user = await get_user_by_username(db_session, username)
    assert verify_password("secret-pass", user.hashed_password)
    assert [r.name for r in user.roles] == ["admin"]
    assert not user.disabled


@pytest.mark.asyncio
async def test_create_rejects_duplicates_and_unknown_roles(db_session):
    username = await _make_user(db_session)
    with pytest.raises(cli.CommandError, match="already exists"):
        await cli.add_user(
            db_session, username, "other@test.example", "pw-12345", ["user"]
        )
    with pytest.raises(cli.CommandError, match="already exists"):
        await cli.add_user(
            db_session, _name(), f"{username}@test.example", "pw-12345", ["user"]
        )
    with pytest.raises(cli.CommandError, match="Roles not found"):
        await cli.add_user(
            db_session, _name(), f"{_name()}@x.example", "pw-12345", ["boss"]
        )


@pytest.mark.asyncio
async def test_disable_blocks_login_and_enable_restores_it(db_session, client):
    username = await _make_user(db_session)
    user = await get_user_by_username(db_session, username)
    await _give_refresh_token(db_session, user.id)
    creds = {"username": username, "password": "original-pass"}

    await cli.set_disabled(db_session, username, True)
    assert (await client.post("/api/v1/auth/token", data=creds)).status_code == 401
    assert await _refresh_token_count(db_session, user.id) == 0

    await cli.set_disabled(db_session, username, False)
    assert (await client.post("/api/v1/auth/token", data=creds)).status_code == 200


@pytest.mark.asyncio
async def test_list_includes_roles_and_state(db_session):
    username = await _make_user(db_session, roles=("admin", "user"))
    await cli.set_disabled(db_session, username, True)
    listed = {u.username: u for u in await cli.list_users(db_session)}
    assert sorted(r.name for r in listed[username].roles) == ["admin", "user"]
    assert listed[username].disabled
    assert "admin" in listed


# ---------------------------------------------------------------------------
# Password input
# ---------------------------------------------------------------------------


def test_password_from_stdin(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("from-stdin-pw\nignored\n"))
    assert cli.read_password(from_stdin=True) == "from-stdin-pw"


def test_password_too_short(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    with pytest.raises(cli.CommandError, match="at least 8"):
        cli.read_password(from_stdin=True)


def test_password_prompts_must_match(monkeypatch):
    answers = iter(["first-password", "second-password"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: next(answers))
    with pytest.raises(cli.CommandError, match="don't match"):
        cli.read_password(from_stdin=False)


def test_password_is_never_an_argument():
    parser = cli.build_parser()
    for command in ("reset-password", "create"):
        with pytest.raises(SystemExit):
            parser.parse_args(
                [command, "someone", "--email", "a@b.c", "--password", "x"]
            )


# ---------------------------------------------------------------------------
# main(): the real entry point, with its own engine and event loop
# ---------------------------------------------------------------------------


def test_main_create_reset_and_exit_codes(monkeypatch, capsys):
    username = _name()

    monkeypatch.setattr("sys.stdin", io.StringIO("first-password\n"))
    assert (
        cli.main(
            [
                "create",
                username,
                "--email",
                f"{username}@test.example",
                "--role",
                "admin",
                "--password-stdin",
            ]
        )
        == 0
    )
    assert f"Created user '{username}' with roles: admin" in capsys.readouterr().out

    monkeypatch.setattr("sys.stdin", io.StringIO("second-password\n"))
    assert cli.main(["reset-password", username, "--password-stdin"]) == 0

    async def stored_hash():
        from app.db.session import AsyncSessionLocal, engine

        async with AsyncSessionLocal() as session:
            user = await get_user_by_username(session, username)
        await engine.dispose()
        return user.hashed_password

    assert verify_password("second-password", asyncio.run(stored_hash()))

    assert cli.main(["reset-password", "nobody-here", "--password-stdin"]) == 1
    assert "No user named 'nobody-here'" in capsys.readouterr().err

    assert cli.main(["list"]) == 0
    assert username in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Initial migration: no default admin/admin
# ---------------------------------------------------------------------------


def test_settings_have_no_default_admin_password():
    assert type(settings).model_fields["default_admin_password"].default is None


@pytest.mark.parametrize("password", [None, "migrated-pass"])
def test_initial_migration_creates_admin_only_with_password(monkeypatch, password):
    from alembic import command
    from alembic.config import Config

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "migrate.sqlite3"
        # env.py reads the URL from settings when it is loaded
        monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{db_path}")
        monkeypatch.setattr(settings, "default_admin_username", "admin")
        monkeypatch.setattr(settings, "default_admin_password", password)

        cfg = Config(str(_REPO_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(_REPO_ROOT / "alembic"))
        command.upgrade(cfg, "4938049611fc")

        con = sqlite3.connect(db_path)
        try:
            roles = {r for (r,) in con.execute("SELECT name FROM roles")}
            hashes = [h for (h,) in con.execute("SELECT hashed_password FROM users")]
        finally:
            con.close()

    assert roles == {"admin", "user"}
    if password is None:
        assert hashes == []
    else:
        assert len(hashes) == 1 and verify_password(password, hashes[0])
