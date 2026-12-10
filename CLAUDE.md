# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

FastAPI-based backend providing JWT + API key authentication and user management. Designed to be extended with application-specific routes. Supports both SQLite (development) and PostgreSQL/TimescaleDB (production).

## Setup & Running

```bash
# Install dependencies and generate .env
./setup.sh

# Start with Docker (auto-selects db profile from .env)
./start.sh

# Or run directly (runs migrations then starts server)
./entrypoint.sh

# Run server manually
poetry run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

### Docker image

The image contains no `.env` or secrets (see `.dockerignore`); config is supplied at runtime. Real environment variables always take precedence over a bind-mounted `.env` (pydantic-settings reads `.env` itself; `entrypoint.sh` never exports it). Only `SECRET_KEY` and `DATABASE_URL` (or the `POSTGRES_*`/`DB_*` vars) are required.

```bash
docker build -t api .
docker run -e DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/db -e SECRET_KEY=... api
```

`entrypoint.sh` runs `app/scripts/wait_for_db.py` (retries `SELECT 1` with backoff, creates the target Postgres DB if missing, skipped for SQLite), then `alembic upgrade head`, then uvicorn (`--reload` when `ENVIRONMENT=Development`). Optional runtime vars: `DB_WAIT_TIMEOUT` (seconds, default 60) and `RUN_MIGRATIONS=false` (to run migrations as a separate job/init container).

## User Accounts from the Command Line

`app/scripts/users.py` manages accounts on the server, without the web UI or email. It's the supported way to recover a lost password:

```bash
poetry run python -m app.scripts.users list
poetry run python -m app.scripts.users reset-password <username>
poetry run python -m app.scripts.users create <username> --email <email> [--role admin] [--full-name "..."]
poetry run python -m app.scripts.users disable <username>    # and: enable
# Docker:
docker compose exec <backend service> python -m app.scripts.users reset-password <username>
```

- Passwords are asked for twice without echoing; scripts pass one on stdin with `--password-stdin`. Never add an option that takes a password as an argument (it would show in `ps` and shell history).
- `reset-password` and `disable` revoke the user's refresh tokens, signing them out everywhere; an access token already issued lasts until it expires.
- Exits 1 on errors (unknown user, mismatched passwords, duplicate username/email, unknown role).

### First admin account

The initial migration creates the first admin from `DEFAULT_ADMIN_*` only when `DEFAULT_ADMIN_PASSWORD` is set. There is no default password: without one, the migration creates the roles but no admin, and you run `python -m app.scripts.users create <name> --email <email> --role admin`. `setup.sh` generates a random `DEFAULT_ADMIN_PASSWORD` and prints it once.

## Database Migrations

```bash
# Apply migrations
poetry run alembic upgrade head

# Create a new migration (after modifying models)
poetry run alembic revision --autogenerate -m "description"
```

**Important:** `alembic/env.py` imports models via `import app.models`. When adding new model files, import them in `env.py` after the existing import. New models must inherit from the same `Base` class in `app/models.py`.

## Tests

```bash
# Default: temp SQLite file, schema via Base.metadata.create_all
poetry run pytest

# Against PostgreSQL: creates a throwaway test_<random> DB on that server,
# builds the schema with `alembic upgrade head`, drops it afterwards
docker run -d --rm --name pg-test -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgres:16
TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/postgres poetry run pytest
```

Mark Postgres-only tests with `@pytest.mark.postgres` (skipped on the SQLite run); no `conftest.py` edits needed. `tests/test_postgres.py` checks that migrations match `app/models.py` and that timestamptz round-trips. CI runs the suite on both backends.

## Linting & Formatting

```bash
poetry run black app/
poetry run isort app/
poetry run flake8 app/ --ignore=E501
poetry run mypy app/
```

Pre-commit hooks run black, isort, flake8, and mypy automatically on commit.

**Python version:** Keep `target-version` in `[tool.black]` (and the `python = "^X.Y"` constraint in `[tool.poetry.dependencies]`) in sync with the minimum Python version that OpenRVDAS ships on production. Don't bump these to match a dev machine's Python version.

## Architecture

### Request Flow

```
HTTP Request → FastAPI Route (app/api/*.py)
              → Auth dependency (app/auth.py decorators)
              → DB CRUD function (app/db/*.py)
              → SQLAlchemy AsyncSession (app/db/session.py)
              → PostgreSQL or SQLite
```

### Key Modules

- **`app/main.py`** — FastAPI app init, lifespan (calls `init_db`), CORS, router registration. Also hosts the `GET /api/v1/apikeys/routes` endpoint that lists all API-key-accessible routes.
- **`app/auth.py`** — All auth dependency factories: `jwt_required()`, `apikey_required()`, `apikey_or_jwt_required()`, `get_current_user`, `get_current_user_optional`. JWT creation and validation lives here too.
- **`app/config.py`** — `Settings` via pydantic-settings, loaded from `.env`.
- **`app/models.py`** — SQLAlchemy ORM models: `User`, `Role` (M2M via `user_roles`), `APIKey`, `APIKeyPermission`, `PasswordResetToken`, `RefreshToken`. All share the same `Base`.
- **`app/schemas.py`** — Pydantic v2 schemas for all models.
- **`app/utils.py`** — Password hashing (bcrypt), API key hashing (SHA-256), SendGrid email helper.
- **`app/db/session.py`** — Async SQLAlchemy engine + `AsyncSessionLocal`. `init_db()` calls `create_all` on startup.
- **`app/db/`** — Plain async CRUD functions (no base class); one file per domain (`users.py`, `apikeys.py`, `auth.py`).

### Authentication

Three dependency factories in `app/auth.py`:

| Factory | Header | Enforces |
|---------|--------|----------|
| `jwt_required(required_roles=(...))` | `Authorization: Bearer <token>` | JWT validity + optional role check |
| `apikey_required(route, method)` | `X-API-Key: <key>` | Key active + per-route permission |
| `apikey_or_jwt_required(route, method, required_roles)` | Either | Rejects if both provided |

JWT: access token (15 min) + refresh token in HttpOnly cookie (7 days). API keys are SHA-256 hashed at creation; the raw key is revealed only once (`APIKeyRevealSchema`).

### Adding New Routes

See `app/api/examples.py` — it demonstrates all auth patterns (no auth, JWT, admin-only JWT, API key, either). Use it as a template:

```python
router = APIRouter(prefix="/api/v1/myroutes", tags=["My Feature"])

@router.get("", dependencies=[Depends(apikey_or_jwt_required())])
async def my_endpoint(session: AsyncSession = Depends(get_async_session)):
    ...
```

Then register in `app/main.py`:
```python
from app.api import myroutes
app.include_router(myroutes.router)
```

### Database Backend

Controlled by `DATABASE_URL` in `.env`:
- `sqlite+aiosqlite:///./db.sqlite3` — default/development
- `postgresql+asyncpg://user:pass@host:port/db` — production

**Switching to TimescaleDB:** Replace `app/models.py` with `app/models.py.timescale` and `alembic/env.py` with `alembic/env.py.timescale`. Docker profiles: `timescale-db` or `sqlite-db`.

### API Routes (all prefixed `/api/v1/`)

| Router | Auth | Purpose |
|--------|------|---------|
| `auth` | None/Optional | JWT login, refresh, password reset |
| `apikeys` | JWT | CRUD for API keys and permissions |
| `profile` | JWT | Current user profile and password |
| `users` | None | Username/email availability checks |
| `examples` | Various | Auth pattern reference (not for production) |

### Environment Variables

Key `.env` variables (generated by `setup.sh`):

```
DATABASE_URL=sqlite+aiosqlite:///./db.sqlite3
SECRET_KEY=<auto-generated>
ACCESS_TOKEN_EXPIRE_MINUTES=15
REFRESH_TOKEN_EXPIRE_DAYS=7
ENVIRONMENT=Development
FRONTEND_URL=http://localhost:5173
SENDGRID_API_KEY=          # Optional
SENDGRID_FROM_EMAIL=       # Optional
DEFAULT_ADMIN_USERNAME=admin
DEFAULT_ADMIN_PASSWORD=<random, from setup.sh>   # no default; without it no admin is created
```

API docs available at `http://localhost:8000/docs` when running.

## Branching & PR Workflow

This repo is a shared boilerplate/template (`main`) that individual UI projects (e.g. `openrvdas`) branch off of. There are two parallel tracks, mirrored in both `frontend` and `backend`:

```
main                              — shared template baseline
 └─ dev                           — base-improvement integration branch
     └─ issue_NNN                 — base-improvement work → PR → dev

main
 └─ <project> (e.g. openrvdas)    — a project's long-lived branch off main
     └─ <project>_dev (e.g. openrvdas_dev)  — project's integration branch
         └─ issue_NNN              — project-specific work → PR → <project>_dev
```

Issue branches are named `issue_NNN`, where `NNN` is the GitHub issue number zero-padded to 3 digits (e.g. issue #7 → `issue_007`, issue #42 → `issue_042`, issue #123 → `issue_123`).

- **Base/template improvements** (generic, reusable): cut an `issue_NNN` branch from `dev`, PR into `dev`.
- **Project-specific work** (e.g. OpenRVDAS features): cut an `issue_NNN` branch from `<project>_dev` (e.g. `openrvdas_dev`), PR into `<project>_dev`.
- `<project>_dev` merges into `<project>` via PR the same way `dev` merges into `main`.
- Never push issue work directly to `dev`, `<project>_dev`, `main`, or `<project>`.
- All PRs are merged through the GitHub UI (not `git merge`/`gh pr merge` from the CLI).
- Close the linked issue as soon as its PR merges into `dev`/`<project>_dev` — don't wait for the change to reach `main`. GitHub's own `Closes #N` auto-close only fires once the commit lands on the default branch (`main`), and even then isn't fully reliable, so close manually at dev-merge time by default. Exception: leave it open if the issue or PR explicitly says not to close it yet (e.g. it tracks more than just that one PR).
- When `main` gets a new release, open issues to rebase each `<project>` branch and its `<project>_dev` branch against the updated `main`, so projects stay current with base improvements.

See `RELEASING.md` for the step-by-step procedure to cut a release of `main`.
