"""Manage user accounts from the command line, without the web UI or email.

Run on the server, with the app's normal settings (.env / environment)::

    python -m app.scripts.users list
    python -m app.scripts.users reset-password <username>
    python -m app.scripts.users create <username> --email <email> [--role admin]
    python -m app.scripts.users disable <username>
    python -m app.scripts.users enable <username>

In Docker: ``docker compose exec <backend service> python -m app.scripts.users ...``

Passwords are asked for twice without echoing. Scripts (e.g. installers) can
pass one on stdin with ``--password-stdin``. A password is never accepted as a
command-line argument, where it would show up in ``ps`` and shell history.

Resetting a password or disabling an account signs the user out everywhere
by revoking their refresh tokens. An access token already issued stays valid
until it expires (ACCESS_TOKEN_EXPIRE_MINUTES).

Exit status: 0 on success, 1 on any error (unknown user, passwords that
don't match, etc.).
"""

import argparse
import asyncio
import getpass
import sys
from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.auth import revoke_refresh_token
from app.db.users import create_user, get_user_by_email, get_user_by_username
from app.models import User
from app.utils import get_password_hash

# Same minimum as the API's password reset and change endpoints.
MIN_PASSWORD_LENGTH = 8


class CommandError(Exception):
    """An error to report to the operator, followed by exit status 1."""


# ---------------------------------------------------------------------------
# Password input
# ---------------------------------------------------------------------------


def read_password(from_stdin: bool) -> str:
    """Read a new password from stdin, or ask for it twice on the terminal."""
    if from_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("New password: ")
        if getpass.getpass("Repeat new password: ") != password:
            raise CommandError("Passwords don't match")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise CommandError(
            f"Password must be at least {MIN_PASSWORD_LENGTH} characters"
        )
    return password


# ---------------------------------------------------------------------------
# Commands: each takes an open session, so tests can run them directly
# ---------------------------------------------------------------------------


async def _get_user(session: AsyncSession, username: str) -> User:
    user = await get_user_by_username(session, username)
    if user is None:
        raise CommandError(f"No user named '{username}'")
    return user


async def list_users(session: AsyncSession) -> List[User]:
    result = await session.execute(
        select(User).options(selectinload(User.roles)).order_by(User.username)
    )
    return list(result.scalars().all())


async def reset_password(session: AsyncSession, username: str, password: str) -> None:
    user = await _get_user(session, username)
    user.hashed_password = get_password_hash(password)
    await session.commit()
    await revoke_refresh_token(session, user_id=user.id)


async def add_user(
    session: AsyncSession,
    username: str,
    email: str,
    password: str,
    roles: List[str],
    full_name: Optional[str] = None,
) -> User:
    if await get_user_by_username(session, username):
        raise CommandError(f"A user named '{username}' already exists")
    if await get_user_by_email(session, email):
        raise CommandError(f"A user with email '{email}' already exists")
    try:
        return await create_user(
            session,
            username=username,
            full_name=full_name,
            email=email,
            hashed_password=get_password_hash(password),
            roles=roles,
        )
    except ValueError as e:  # unknown role
        raise CommandError(str(e)) from e


async def set_disabled(session: AsyncSession, username: str, disabled: bool) -> None:
    user = await _get_user(session, username)
    user.disabled = disabled
    await session.commit()
    if disabled:
        await revoke_refresh_token(session, user_id=user.id)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.scripts.users",
        description="Manage user accounts from the command line.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List users, their roles and whether disabled")

    p = sub.add_parser("reset-password", help="Set a new password for a user")
    p.add_argument("username")
    p.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the new password from the first line of stdin",
    )

    p = sub.add_parser("create", help="Create a user")
    p.add_argument("username")
    p.add_argument("--email", required=True)
    p.add_argument("--full-name")
    p.add_argument(
        "--role",
        action="append",
        dest="roles",
        metavar="ROLE",
        help="Role to give the user; repeat for several (default: user)",
    )
    p.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the password from the first line of stdin",
    )

    for name, help_text in (
        ("disable", "Lock a user out without deleting the account"),
        ("enable", "Let a disabled user log in again"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("username")

    return parser


async def run(args: argparse.Namespace) -> str:
    """Run one command and return the message to print on success."""
    # Imported here so the engine is created only when a command actually runs.
    from app.db.session import AsyncSessionLocal, engine

    try:
        async with AsyncSessionLocal() as session:
            if args.command == "list":
                users = await list_users(session)
                lines = [
                    f"{u.username}\t{','.join(sorted(r.name for r in u.roles)) or '-'}"
                    f"\t{'disabled' if u.disabled else 'active'}\t{u.email}"
                    for u in users
                ]
                return "\n".join(lines) if lines else "No users"

            if args.command == "reset-password":
                await _get_user(session, args.username)  # fail before prompting
                password = read_password(args.password_stdin)
                await reset_password(session, args.username, password)
                return f"Password for '{args.username}' reset; their sessions were signed out"

            if args.command == "create":
                password = read_password(args.password_stdin)
                user = await add_user(
                    session,
                    username=args.username,
                    email=args.email,
                    password=password,
                    roles=args.roles or ["user"],
                    full_name=args.full_name,
                )
                roles = ",".join(sorted(r.name for r in user.roles))
                return f"Created user '{user.username}' with roles: {roles}"

            if args.command in ("disable", "enable"):
                await set_disabled(session, args.username, args.command == "disable")
                return f"User '{args.username}' {args.command}d"

            raise CommandError(f"Unknown command '{args.command}'")
    finally:
        await engine.dispose()


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        print(asyncio.run(run(args)))
    except CommandError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
