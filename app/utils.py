import hashlib
import logging
from uuid import UUID

import bcrypt

from app.config import settings
from app.mailer import email_configured, send_email

logger = logging.getLogger(__name__)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode(), hashed_password.encode())


def get_password_hash(password: str) -> str:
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
