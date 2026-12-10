import hashlib
import logging
from typing import Optional
from uuid import UUID

import bcrypt

from app.config import settings
from app.mailer import email_configured, send_email

logger = logging.getLogger(__name__)


# bcrypt only uses the first 72 bytes of a password. bcrypt 4 silently ignored
# the rest; bcrypt 5 raises ValueError. Passwords are limited to 72 bytes of
# UTF-8 wherever they are set (see app.schemas.NewPassword).
MAX_PASSWORD_BYTES = 72
MIN_PASSWORD_LENGTH = 8


def password_problem(password: str) -> Optional[str]:
    """Why a new password is unacceptable, or None if it's fine."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters"
    if len(password.encode()) > MAX_PASSWORD_BYTES:
        return (
            f"Password must be at most {MAX_PASSWORD_BYTES} bytes "
            "(fewer characters if it uses accented letters or symbols)"
        )
    return None


def verify_password(plain_password: str, hashed_password: str) -> bool:
    encoded = plain_password.encode()
    # Too long to have been set, so it can't match (and bcrypt 5 would raise).
    if len(encoded) > MAX_PASSWORD_BYTES:
        return False
    return bcrypt.checkpw(encoded, hashed_password.encode())


def get_password_hash(password: str) -> str:
    # Raises ValueError for passwords over 72 bytes under bcrypt 5 and later;
    # callers validate with password_problem() first.
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def get_apikey_hash(apikey: str) -> str:
    return hashlib.sha256(apikey.encode()).hexdigest()


def send_reset_email(email: str, token: str) -> bool:
    """Send a password reset email using the configured transport.

    The reset link contains a live token, so it is never logged, except when
    no transport is configured and ENVIRONMENT=Development, so a developer can
    still follow the link.
    """
    reset_link = f"{settings.frontend_url}/reset-password?token={token}"

    if not email_configured():
        if settings.environment == "Development":
            logger.warning(
                "[DEV] No email transport configured; reset link for %s: %s",
                email,
                reset_link,
            )
        else:
            logger.warning(
                "No email transport configured; password reset email for %s not sent",
                email,
            )
        return False

    return send_email(
        to=email,
        subject="Password Reset Request",
        text=f"Click the following link to reset your password: {reset_link}",
        html=f"""
            <p>Hello,</p>
            <p>You requested a password reset. Click the link below to set a new password:</p>
            <p><a href="{reset_link}">Reset Password</a></p>
            <p>If you did not request this, you can safely ignore this email.</p>
        """,
    )


def cast_uuid(val):
    return str(val) if isinstance(val, UUID) else val
