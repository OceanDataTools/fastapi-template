# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

FastAPI-based backend providing JWT + API key authentication and user management. Designed to be extended with application-specific routes. Supports both SQLite (development) and PostgreSQL/TimescaleDB (production).

## Submodule & Git Workflow

`web_backend` and `web_frontend` are git submodules of the parent `openrvdas` repo. Their HEADs are detached by default; all branch work lives on the `openrvdas` branch.

After committing changes in a submodule:

```bash
git switch openrvdas           # reattach HEAD
git merge --ff-only <sha>      # fast-forward to your commit
git push origin openrvdas
```

Then update the parent repo's submodule pointer:

```bash
git -C /opt/openrvdas add web_backend web_frontend
git -C /opt/openrvdas commit -m "Update submodules: ..."
git -C /opt/openrvdas push origin <branch>
```

**Always run `poetry` from `/opt/openrvdas/web_backend`.** The parent repo has its own `/opt/openrvdas/pyproject.toml` (OpenRVDAS core deps). Running poetry from the repo root or `web_frontend` will pick that file up instead and resolve the wrong dependency set.

## Testing

```bash
poetry run pytest tests/ -q --tb=short
```

61 tests cover auth, loggers, configuration endpoints, WebSocket token validation, connection streaming, and `get_status`. The pre-commit hook runs them automatically on every commit.

**Cache invalidation in tests:** `CachedAsyncCRUDBase` caches DB reads in memory. Direct DB inserts (seeding test data) bypass the CRUD write path and won't invalidate the cache automatically. After seeding, call `await <crud>._invalidate()` for each affected CRUD object, otherwise the API will return stale data.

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
- Exits 1 on errors (unknown user, mismatched passwords, a password under 8 characters or over 72 bytes, duplicate username/email, unknown role).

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

## Dependencies

`pyproject.toml` and `poetry.lock` are what CI and the Docker image install. `requirements.txt` is for installs without Poetry (the OpenRVDAS installer uses it), so it must match `[tool.poetry.dependencies]` by hand:

- Its minimum for each package is the version in `poetry.lock`, which is what CI tested.
- Its cap matches Poetry's caret range: below the next major, or for `0.x` packages below the next minor.

Change both files in the same PR, including the PRs Dependabot opens (`.github/dependabot.yml`), which only update `pyproject.toml` and `poetry.lock`.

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
- **`app/utils.py`** — Password hashing (bcrypt), API key hashing (SHA-256), password reset email. `password_problem()` is the one password rule (8 characters to 72 bytes of UTF-8, bcrypt's limit; bcrypt 5 raises above it): the API schemas use it through `schemas.NewPassword`, and so does the command-line tool. Any new place that sets a password must use it too.
- **`app/mailer.py`** — Outgoing email: `send_email()` over SMTP or SendGrid, chosen by configuration (`email_transport()`, `email_configured()`). Never log message bodies; reset emails contain live tokens.
- **`app/db/session.py`** — Async SQLAlchemy engine + `AsyncSessionLocal`. `init_db()` calls `create_all` on startup.
- **`app/db/`** — Plain async CRUD functions (no base class); one file per domain (`users.py`, `apikeys.py`, `auth.py`).

### Authentication

Three dependency factories in `app/auth.py`:

| Factory | Header | Enforces |
|---------|--------|----------|
| `jwt_required(required_roles=(...))` | `Authorization: Bearer <token>` | JWT validity + optional role check |
| `apikey_required(route, method)` | `X-API-Key: <key>` | Key active + per-route permission |
| `apikey_or_jwt_required(route, method, required_roles)` | Either | Rejects if both provided |

JWT: an access token (15 min) in the JSON body, and a refresh token only in an HttpOnly cookie, never in a response body. API keys are SHA-256 hashed at creation; the raw key is revealed only once (`APIKeyRevealSchema`).

**Login sessions and refresh tokens** (`app/db/auth.py`):
- A refresh token is a random string, not a JWT. The `refresh_tokens` table stores only its SHA-256 (`token_hash`).
- Each login starts a separate session that ends `REFRESH_TOKEN_EXPIRE_DAYS` after login. Refreshing doesn't extend it, and other devices stay signed in.
- `POST /auth/refresh` reads the user and their roles from the database, so role changes and disabling take effect at the next refresh. A disabled or deleted user gets 401, and their tokens are revoked.
- Every refresh **rotates** the token. The successor is an HMAC of the old token keyed by `SECRET_KEY`, and the old row is kept with `rotated_at` set until the session expires.
- Presenting a rotated token again within `REFRESH_REUSE_GRACE_SECONDS` (30) returns the same successor, for example when two tabs refresh at once. Presenting it **after** that window is treated as theft: every refresh token of that user is revoked.

### Adding New Routes

See `app/api/examples.py` — it demonstrates all auth patterns (no auth, JWT, admin-only JWT, API key, either). Use it as a template. It is served only when `ENVIRONMENT=Development`, so its routes don't exist in production (404, not in `/docs`, not offered by `/apikeys/routes`):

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
| `auth` | None/Optional | JWT login, refresh, logout, `GET /auth/features`; registration and password reset only when enabled (see below) |
| `apikeys` | JWT | CRUD for API keys and permissions |
| `profile` | JWT | Current user profile; the password changes only through `POST /profile/change-password`, which checks the current one |
| `users` | JWT, or public + rate limited while self-registration is on | Username/email availability checks |
| `examples` | Various | Auth pattern reference; registered only when `ENVIRONMENT=Development` |

### Optional Auth Features

Registration and password reset are switched on and off by settings that are read once at startup. A feature that is off has **no route at all**: it returns 404 and is left out of `/docs`. Enforce new switches the same way, in the backend, rather than only hiding things in the frontend.

| Setting | Default | Routes |
|---|---|---|
| `ALLOW_SELF_REGISTER` | `false` | `POST /auth/register`. While on, `GET /users/available` is also public, limited to `AVAILABILITY_RATE_LIMIT_PER_MINUTE` (30) per client; while off it requires a login. |
| `ALLOW_PASSWORD_RESET` | `true` | `POST /auth/forgot-password`, `POST /auth/reset-password`, only when an email transport is also configured (`email_configured()`). |

`GET /api/v1/auth/features` (public) reports what's on, e.g. `{"self_register": false, "password_reset": false}`, so the frontend can hide links and pages without its own build-time switches. It returns booleans only, never setting values.

`auth.enabled_routers()` decides which auth routers `app/main.py` registers. In tests, use the `client_with(**settings)` fixture to get a client on an app rebuilt with different settings.

### Environment Variables

Key `.env` variables (generated by `setup.sh`):

```
DATABASE_URL=sqlite+aiosqlite:///./db.sqlite3
SECRET_KEY=<auto-generated>
ACCESS_TOKEN_EXPIRE_MINUTES=15
REFRESH_TOKEN_EXPIRE_DAYS=7  # login session length; refreshing doesn't extend it
REFRESH_REUSE_GRACE_SECONDS=30  # Optional; see "Login sessions and refresh tokens"
ENVIRONMENT=Development
EXPOSE_API_DOCS=           # Optional; /docs, /redoc, /openapi.json. Unset: on only in Development
COOKIE_SECURE=             # Optional; Secure flag on the login cookie. Unset: on only in Production
FRONTEND_URL=http://localhost:5173
ALLOW_SELF_REGISTER=false  # POST /auth/register; off by default
ALLOW_PASSWORD_RESET=true  # also needs an email transport below
EMAIL_FROM=                # Optional; sender address (falls back to SENDGRID_FROM_EMAIL)
SMTP_HOST=                 # Optional; turns on SMTP (takes precedence over SendGrid)
SMTP_PORT=587
SMTP_USERNAME=             # Login only when both username and password are set
SMTP_PASSWORD=
SMTP_STARTTLS=true         # STARTTLS (port 587)
SMTP_SSL=false             # Implicit TLS (port 465); overrides SMTP_STARTTLS
SENDGRID_API_KEY=          # Optional; used when SMTP_HOST is unset
SENDGRID_FROM_EMAIL=       # Optional
DEFAULT_ADMIN_USERNAME=admin
DEFAULT_ADMIN_PASSWORD=<random, from setup.sh>   # no default; without it no admin is created
```

With no transport configured, no email is sent; the password reset link is logged only when `ENVIRONMENT=Development`. For local testing, `./start.sh` in Development starts a Mailpit container (`development-only` profile; web UI at `http://localhost:8025`); point the backend at it with `SMTP_HOST=mailpit SMTP_PORT=1025 SMTP_STARTTLS=false`.

API docs are at `http://localhost:8000/docs` (and `/redoc`, `/openapi.json`) when `ENVIRONMENT=Development`. Elsewhere all three return 404 unless `EXPOSE_API_DOCS=true`; `EXPOSE_API_DOCS=false` turns them off in Development too. The setting is read once, when the app is built.

The refresh-token cookie is `Secure` when `ENVIRONMENT=Production` unless `COOKIE_SECURE` says otherwise. Browsers drop `Secure` cookies on plain-HTTP pages (`localhost` excepted), and the frontend restores the session from that cookie, so a Production deployment served over HTTP logs users out on every reload unless `COOKIE_SECURE=false`. That sends the session cookie unencrypted: use it only on a trusted network, and prefer HTTPS.

## Branching & PR Workflow

This repo is a shared boilerplate/template (`main`) that individual UI projects (e.g. `openrvdas`, this branch) branch off of. There are two parallel tracks, mirrored in both `frontend` and `backend`:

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
