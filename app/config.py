from pathlib import Path
from typing import List, Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = str(BASE_DIR / ".env")


class Settings(BaseSettings):
    postgres_user: Optional[str] = None
    postgres_password: Optional[str] = None
    db_host: Optional[str] = None
    db_port: Optional[str] = None
    postgres_db: Optional[str] = None

    origins: List = ["http://localhost:5173"]
    secret_key: str
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7  # how long a login session lasts
    # A refresh token presented again within this many seconds of being
    # rotated (e.g. two tabs refreshing at once) gets the same successor;
    # after that, reuse revokes all of the user's sessions. See app/db/auth.py.
    refresh_reuse_grace_seconds: int = 30
    # "Development" enables uvicorn --reload and non-secure cookies; default to
    # the safe choice when nothing is configured (e.g. a bare container).
    environment: str = "Production"
    # /docs, /redoc and /openapi.json. Unset: served only in Development, so a
    # deployment doesn't publish its API description without authentication.
    expose_api_docs: Optional[bool] = None
    # Secure flag on the refresh-token cookie. Unset: on only in Production.
    # Browsers drop Secure cookies on plain-HTTP pages, so a Production
    # deployment served over HTTP needs false, or users are logged out on
    # every reload. false sends the session cookie unencrypted: use it only on
    # a trusted network.
    cookie_secure: Optional[bool] = None

    frontend_url: str = "http://localhost:5173"

    # Optional auth features. Routes for a feature that is off are not
    # registered at all. Read once at startup.
    # Self-registration (POST /api/v1/auth/register) is off unless enabled.
    allow_self_register: bool = False
    # Password reset by email also needs an email transport (see below); without
    # one it is off whatever this says.
    allow_password_reset: bool = True
    # Per-client limit on the public GET /api/v1/users/available (only public
    # when self-registration is on). Behind a reverse proxy, run uvicorn with
    # --proxy-headers so the client address is the real one.
    availability_rate_limit_per_minute: int = 30

    # Outgoing email (see app/mailer.py). SMTP is used when SMTP_HOST is set,
    # otherwise SendGrid when SENDGRID_API_KEY is set; with neither, no email
    # is sent. EMAIL_FROM falls back to SENDGRID_FROM_EMAIL.
    email_from: Optional[str] = None

    smtp_host: Optional[str] = None
    smtp_port: int = 587
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_starttls: bool = True  # upgrade with STARTTLS (port 587)
    smtp_ssl: bool = False  # implicit TLS (port 465); overrides SMTP_STARTTLS
    smtp_timeout: float = 10.0  # seconds

    sendgrid_api_key: Optional[str] = None
    sendgrid_from_email: Optional[str] = None

    # looks for env var DATABASE_URL, if not found it's constructed from postgres vars
    # (BaseSettings validates defaults, so build_db_url always runs)
    database_url: str = ""

    @field_validator("database_url", mode="before")
    @classmethod
    def build_db_url(cls, v, info):
        if v:
            return v
        data = info.data
        return (
            f"postgresql+asyncpg://"
            f"{data.get('postgres_user')}:{data.get('postgres_password')}"
            f"@{data.get('db_host')}:{data.get('db_port')}/"
            f"{data.get('postgres_db')}"
        )

    cached_data_server_host: str = "localhost"
    cached_data_server_port: int = 8766

    # Read only by the initial migration, to create the first admin account.
    # There is deliberately no default password: without DEFAULT_ADMIN_PASSWORD
    # the migration skips the admin, which is then created with
    # `python -m app.scripts.users create <name> --email <email> --role admin`.
    default_admin_username: Optional[str] = "admin"
    default_admin_password: Optional[str] = None
    default_admin_fullname: Optional[str] = "Administrator"
    default_admin_email: Optional[str] = "odt_project_admin@oceandatatools.org"

    @field_validator("expose_api_docs", "cookie_secure", mode="before")
    @classmethod
    def blank_means_unset(cls, v):
        # EXPOSE_API_DOCS= / COOKIE_SECURE= (empty) in .env means "use the
        # default".
        return None if isinstance(v, str) and not v.strip() else v

    @property
    def api_docs_exposed(self) -> bool:
        if self.expose_api_docs is None:
            return self.environment == "Development"
        return self.expose_api_docs

    @property
    def refresh_cookie_secure(self) -> bool:
        if self.cookie_secure is None:
            return self.environment == "Production"
        return self.cookie_secure

    model_config = {
        "env_file": ENV_FILE,
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }


settings = Settings()
