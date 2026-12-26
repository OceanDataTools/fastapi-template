"""
Shared fixtures for the API test suite.

Backend selection
-----------------
- Default: a temporary SQLite file (not in-memory, so all async connections
  share one database). Schema is built with ``Base.metadata.create_all`` and
  roles + the admin user are seeded here.
- ``TEST_DATABASE_URL`` set (e.g.
  ``postgresql+asyncpg://postgres:postgres@localhost:5432/postgres``): a
  throwaway database ``test_<random>`` is created on that server, the schema
  is built with ``alembic upgrade head`` (so migrations are exercised, and the
  initial migration seeds roles + admin from ``DEFAULT_ADMIN_*``), and the
  database is dropped at the end of the session.

Postgres-only tests: mark them ``@pytest.mark.postgres``; they are skipped
on the SQLite run. ``TEST_DB_IS_POSTGRES`` is importable for finer checks.

``TEST_SQLITE_NO_RETURNING=1`` (SQLite only): run as on an SQLite older than
3.35, such as RHEL/Rocky 9's 3.34, which has no ``RETURNING``. SQLAlchemy then
can't fetch values the database generates (``server_default=func.now()``) as
part of an INSERT and leaves them unloaded, so code that reads one before it
is loaded fails with ``MissingGreenlet``, which a newer SQLite hides (#139).

All env vars are set before any app module is imported so pydantic-settings
picks them up.
"""

import asyncio
import os
import secrets
import tempfile
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

# ── must come before any app imports ──────────────────────────────────────────
_REPO_ROOT = Path(__file__).resolve().parent.parent
_TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
TEST_DB_IS_POSTGRES = bool(_TEST_DATABASE_URL)

_TEST_DB_PATH = None  # SQLite file path
_PG_SERVER_URL = None  # maintenance-DB URL used to create/drop the test DB
_PG_TEST_DB = None  # name of the throwaway Postgres database


def _pg_admin_engine():
    return create_async_engine(_PG_SERVER_URL, isolation_level="AUTOCOMMIT")


async def _pg_create_db() -> None:
    engine = _pg_admin_engine()
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{_PG_TEST_DB}"'))
    finally:
        await engine.dispose()


async def _pg_drop_db() -> None:
    engine = _pg_admin_engine()
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(f'DROP DATABASE IF EXISTS "{_PG_TEST_DB}" WITH (FORCE)')
            )
    finally:
        await engine.dispose()


_pg_dropped = False


def _pg_drop_db_once() -> None:
    global _pg_dropped
    if _pg_dropped:
        return
    _pg_dropped = True
    asyncio.run(_pg_drop_db())


if TEST_DB_IS_POSTGRES:
    _server = make_url(_TEST_DATABASE_URL)
    if _server.get_backend_name() != "postgresql":
        raise RuntimeError(
            f"TEST_DATABASE_URL must be a PostgreSQL URL, got '{_server.drivername}'"
        )
    _server = _server.set(drivername="postgresql+asyncpg")
    _PG_SERVER_URL = _server
    _PG_TEST_DB = f"test_{secrets.token_hex(6)}"
    # Dropped in pytest_unconfigure, which runs even after setup/collection
    # errors or Ctrl-C (atexit is too late: asyncio can't run at shutdown).
    asyncio.run(_pg_create_db())
    os.environ["DATABASE_URL"] = _server.set(database=_PG_TEST_DB).render_as_string(
        hide_password=False
    )
else:
    _TEST_DB_FD, _TEST_DB_PATH = tempfile.mkstemp(suffix=".sqlite3")
    os.close(_TEST_DB_FD)  # we only need the path; close the fd immediately
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TEST_DB_PATH}"

os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production-xxxxx")
os.environ.setdefault("ACCESS_TOKEN_EXPIRE_MINUTES", "15")
os.environ.setdefault("REFRESH_TOKEN_EXPIRE_DAYS", "7")
os.environ.setdefault("ENVIRONMENT", "Development")
os.environ.setdefault("FRONTEND_URL", "http://localhost:5173")
# The seeded admin the tests log in as. Forced (not setdefault) so a local
# .env or shell value can't change it; the Alembic seed reads these too.
os.environ["DEFAULT_ADMIN_USERNAME"] = "admin"
os.environ["DEFAULT_ADMIN_PASSWORD"] = "adminpass"
os.environ["DEFAULT_ADMIN_FULLNAME"] = "Test Admin"
os.environ["DEFAULT_ADMIN_EMAIL"] = "admin@test.example"
# ──────────────────────────────────────────────────────────────────────────────

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.auth import create_access_jwt
from app.deps import get_async_server_api, get_async_session
from app.main import app
from app.models import Base, Role
from app import models_openrvdas as _models_openrvdas  # noqa: F401 — registers ORM tables on Base.metadata
from app.utils import get_password_hash
from app.db.users import create_user


# ---------------------------------------------------------------------------
# Postgres-only marker
# ---------------------------------------------------------------------------

def pytest_configure(config):
    config.addinivalue_line(
        "markers", "postgres: test requires PostgreSQL (set TEST_DATABASE_URL)"
    )


def pytest_unconfigure(config):
    if TEST_DB_IS_POSTGRES:
        _pg_drop_db_once()


def pytest_collection_modifyitems(config, items):
    if TEST_DB_IS_POSTGRES:
        return
    skip = pytest.mark.skip(reason="requires PostgreSQL (set TEST_DATABASE_URL)")
    for item in items:
        if "postgres" in item.keywords:
            item.add_marker(skip)


# ---------------------------------------------------------------------------
# Shared test engine
# ---------------------------------------------------------------------------

# asyncpg connections are bound to the event loop that opened them, and
# pytest-asyncio gives each test its own loop, so don't pool on Postgres.
_TEST_ENGINE = create_async_engine(
    os.environ["DATABASE_URL"],
    future=True,
    echo=False,
    **({"poolclass": NullPool} if TEST_DB_IS_POSTGRES else {}),
)

if not TEST_DB_IS_POSTGRES:

    @event.listens_for(_TEST_ENGINE.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()




# What SQLAlchemy turns off for SQLite < 3.35 (sqlite/base.py), plus the two
# flags derived from insert_returning, which are memoized
_RETURNING_FLAGS = (
    "insert_returning",
    "update_returning",
    "delete_returning",
    "insert_executemany_returning",
    "insert_executemany_returning_sort_by_parameter_order",
)


def _without_returning(engine, setattr_=setattr) -> None:
    """Make an engine's dialect behave as on SQLite < 3.35, without RETURNING."""
    dialect = engine.sync_engine.dialect
    for flag in _RETURNING_FLAGS:
        setattr_(dialect, flag, False)


SQLITE_NO_RETURNING = (
    not TEST_DB_IS_POSTGRES and os.environ.get("TEST_SQLITE_NO_RETURNING") == "1"
)
if SQLITE_NO_RETURNING:
    from app.db.session import engine as _app_engine

    # The test engine serves the API; the app's own engine serves
    # AsyncFastAPIServerAPI, which logger_manager uses
    _without_returning(_TEST_ENGINE)
    _without_returning(_app_engine)

_TestSession = sessionmaker(_TEST_ENGINE, expire_on_commit=False, class_=AsyncSession)


# ---------------------------------------------------------------------------
# Session-scoped DB setup
# ---------------------------------------------------------------------------

def _alembic_upgrade_head() -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(_REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_REPO_ROOT / "alembic"))
    # env.py reads the URL from app.config.settings (i.e. DATABASE_URL above)
    command.upgrade(cfg, "head")


async def _setup_sqlite() -> None:
    async with _TEST_ENGINE.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with _TestSession() as session:
        async with session.begin():
            session.add_all([Role(name="admin"), Role(name="user")])

    async with _TestSession() as session:
        await create_user(
            session,
            username="admin",
            full_name="Test Admin",
            email="admin@test.example",
            hashed_password=get_password_hash("adminpass"),
            roles="admin",
        )


async def _teardown_sqlite() -> None:
    async with _TEST_ENGINE.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await _TEST_ENGINE.dispose()


@pytest.fixture(scope="session", autouse=True)
def _db():
    """Synchronous session fixture so the DB is ready before any test event loop starts."""
    if TEST_DB_IS_POSTGRES:
        # Alembic's env.py runs its own event loop, so call it outside one.
        _alembic_upgrade_head()
        yield
        asyncio.run(_TEST_ENGINE.dispose())
        # the database itself is dropped in pytest_unconfigure
    else:
        asyncio.run(_setup_sqlite())
        yield
        asyncio.run(_teardown_sqlite())
        try:
            os.unlink(_TEST_DB_PATH)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Dependency overrides
# ---------------------------------------------------------------------------

async def _override_get_session():
    async with _TestSession() as session:
        yield session


class _AsyncServerAPIMock:
    """Stub that satisfies get_async_server_api without the real lifespan."""
    def __getattr__(self, name):
        return AsyncMock(return_value=None)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def no_returning(monkeypatch):
    """For one test, both engines behave as on SQLite < 3.35, without
    RETURNING (#139); see TEST_SQLITE_NO_RETURNING for the whole suite."""
    from app.db.session import engine as app_engine

    def setattr_(obj, name, value):
        monkeypatch.setattr(obj, name, value, raising=False)

    for engine in (_TEST_ENGINE, app_engine):
        _without_returning(engine, setattr_)


@pytest_asyncio.fixture
async def db_session():
    """Async SQLAlchemy session connected to the test database.

    Use this in tests that need to seed data before making API calls.
    Each test gets a fresh session; data persists for the life of the session.
    """
    async with _TestSession() as session:
        yield session


@pytest_asyncio.fixture
async def client():
    """AsyncClient wired to the FastAPI app with the test DB and a mocked
    AsyncFastAPIServerAPI (so the OpenRVDAS lifespan need not run)."""
    app.dependency_overrides[get_async_session] = _override_get_session
    app.dependency_overrides[get_async_server_api] = lambda: _AsyncServerAPIMock()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client_with(monkeypatch):
    """Factory for clients on an app rebuilt with different settings.

    Which routes exist (e.g. registration, password reset) is decided when the
    app is built, so changing those settings needs a fresh app::

        client = await client_with(allow_self_register=True)

    Settings are restored and app.main is rebuilt afterwards.
    """
    import importlib

    import app.main as main_module
    from app.config import settings

    clients = []

    async def make(**overrides):
        for name, value in overrides.items():
            monkeypatch.setattr(settings, name, value)
        built = importlib.reload(main_module).app
        built.dependency_overrides[get_async_session] = _override_get_session
        built.dependency_overrides[get_async_server_api] = lambda: _AsyncServerAPIMock()
        c = AsyncClient(transport=ASGITransport(app=built), base_url="http://test")
        clients.append(c)
        return c

    yield make

    for c in clients:
        await c.aclose()
    monkeypatch.undo()
    importlib.reload(main_module)


@pytest.fixture
def access_token():
    """Valid access JWT for the seeded admin user."""
    return create_access_jwt({"sub": "admin", "roles": ["admin"]})


@pytest.fixture
def auth_headers(access_token):
    return {"Authorization": f"Bearer {access_token}"}
