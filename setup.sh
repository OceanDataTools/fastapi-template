#!/usr/bin/env bash
set -e

START_DIR="$(pwd)"

# --- Ensure we’re in the script’s directory (project root) ---
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# --- 1. Create .env if missing ---
if [ ! -f ".env" ]; then
  echo "Creating default .env file..."

  SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
  # A random first admin password; there is no built-in default.
  ADMIN_PASSWORD=$(python3 -c "import secrets; print(secrets.token_urlsafe(12))")

  cat > .env <<EOF
###############################################################################
# FOR TIMESCALE BACKED PROJECTS
###############################################################################
# This assumes the backend services are being run via docker. Change DB_HOST to
# 'localhost' if running locally
# DB_HOST=timescaledb
# DB_PORT=5432

########################
# POSTGRESQL Settings
########################
# POSTGRES_USER=postgres
# POSTGRES_PASSWORD=password
# POSTGRES_DB=odt_project_db

########################
# PGADMIN Settings
########################
# PGADMIN_DEFAULT_EMAIL=admin@example.com
# PGADMIN_DEFAULT_PASSWORD=password

###############################################################################
# FOR SQLITE BACKED PROJECTS
###############################################################################
DATABASE_URL=sqlite+aiosqlite:///$SCRIPT_DIR/db.sqlite3

###############################################################################
# Default admin account - DELETE AFTER DB INITIALIZATION
# Read only by the first migration. Without DEFAULT_ADMIN_PASSWORD no admin is
# created; use `python -m app.scripts.users create ... --role admin` instead.
# Reset a lost password with `python -m app.scripts.users reset-password <user>`.
###############################################################################
DEFAULT_ADMIN_USERNAME=admin
DEFAULT_ADMIN_PASSWORD=$ADMIN_PASSWORD
DEFAULT_ADMIN_FULLNAME=Administrator
DEFAULT_ADMIN_EMAIL=odt_project_admin@oceandatatool.org

###############################################################################
# Backend settings
###############################################################################
SECRET_KEY=$SECRET_KEY
ACCESS_TOKEN_EXPIRE_MINUTES=15
REFRESH_TOKEN_EXPIRE_DAYS=7
FRONTEND_URL=http://localhost:5173

###############################################################################
# CachedDataServer proxy settings
###############################################################################
CACHED_DATA_SERVER_HOST=localhost
CACHED_DATA_SERVER_PORT=8766

###############################################################################
# Set to Production before deploying
###############################################################################
ENVIRONMENT=Development

# /docs, /redoc and /openapi.json: unset means on in Development, off otherwise
#EXPOSE_API_DOCS=false

# Secure flag on the login cookie: unset means on in Production only. Set false
# only for a Production deployment served over plain HTTP on a trusted network
# (browsers drop Secure cookies there, logging users out on every reload).
#COOKIE_SECURE=false

###############################################################################
# Optional auth features (routes that are off don't exist)
###############################################################################
# Self-registration (POST /api/v1/auth/register); off by default
ALLOW_SELF_REGISTER=false
# Password reset by email; also needs an email transport (below)
ALLOW_PASSWORD_RESET=true

###############################################################################
# Email Settings (password reset)
#
# SMTP is used when SMTP_HOST is set, otherwise SendGrid when SENDGRID_API_KEY
# is set. With neither, no email is sent. EMAIL_FROM is the sender address for
# either (falls back to SENDGRID_FROM_EMAIL).
###############################################################################
#EMAIL_FROM=noreply@oceandatatools.org

# --- SMTP (any provider or mail relay) ---
#SMTP_HOST=smtp.example.org
#SMTP_PORT=587
#SMTP_USERNAME=
#SMTP_PASSWORD=
#SMTP_STARTTLS=true   # STARTTLS on port 587
#SMTP_SSL=false       # implicit TLS on port 465 (overrides SMTP_STARTTLS)

# --- Local testing with Mailpit (docker-compose development-only profile,
#     web UI at http://localhost:8025); use SMTP_HOST=localhost outside Docker ---
#SMTP_HOST=mailpit
#SMTP_PORT=1025
#SMTP_STARTTLS=false

# --- SendGrid ---
#SENDGRID_API_KEY=SG.xxxxxxx
#SENDGRID_FROM_EMAIL=noreply@oceandatatools.org
EOF
  echo ".env created."
  echo "Initial admin login (created on first migration): admin / ${ADMIN_PASSWORD}"
else
  echo ".env already exists, skipping."
fi

# --- 2. Install dependencies ---
if command -v poetry &>/dev/null; then
  echo "Installing dependencies with Poetry..."
  poetry install --no-root
else
  echo "Poetry not found. Using venv + pip fallback..."
  python3 -m venv .venv
  source .venv/bin/activate
  pip install --upgrade pip
  if [ -f "requirements.txt" ]; then
    pip install -r requirements.txt
  elif [ -f "pyproject.toml" ]; then
    pip install poetry
    poetry export -f requirements.txt --without-hashes -o requirements.txt
    pip install -r requirements.txt
  fi
fi

# --- 3. Create db.sqlite3 if missing ---
if [ ! -f "./db.sqlite3" ]; then
  echo "Creating SQLite database file..."
  touch ./db.sqlite3
fi

cd "$START_DIR"

echo "Setup complete."
