"""Outgoing email, sent over SMTP or SendGrid depending on configuration.

Transport selection (see ``email_transport()``):

1. ``SMTP_HOST`` set                                -> SMTP
2. else ``SENDGRID_API_KEY`` and a sender address   -> SendGrid
3. else                                             -> no transport; nothing is sent

Both transports need a sender address: ``EMAIL_FROM``, falling back to
``SENDGRID_FROM_EMAIL`` so existing SendGrid configurations keep working.
"""

import logging
import smtplib
import ssl
from email.message import EmailMessage
from typing import Literal, Optional

from app.config import settings

logger = logging.getLogger(__name__)

Transport = Literal["smtp", "sendgrid"]


def sender_address() -> Optional[str]:
    """The From address for outgoing mail, or None if none is configured."""
    return settings.email_from or settings.sendgrid_from_email or None


def email_transport() -> Optional[Transport]:
    """Return the configured transport, or None if email can't be sent."""
    if not sender_address():
        return None
    if settings.smtp_host:
        return "smtp"
    if settings.sendgrid_api_key:
        return "sendgrid"
    return None


def email_configured() -> bool:
    """True when a transport is configured and email can be sent."""
    return email_transport() is not None


def send_email(to: str, subject: str, text: str, html: Optional[str] = None) -> bool:
    """Send one message using the configured transport.

    Returns True if the message was accepted for delivery. Failures are logged
    (without the message body, which may contain secrets such as reset tokens)
    and reported as False rather than raised, since callers usually run this as
    a background task.
    """
    transport = email_transport()
    if transport is None:
        logger.warning("No email transport configured; message to %s not sent", to)
        return False

    try:
        if transport == "smtp":
            _send_smtp(to, subject, text, html)
        else:
            _send_sendgrid(to, subject, text, html)
    except Exception as e:  # noqa: BLE001 - report any transport failure
        logger.error("Error sending email to %s via %s: %s", to, transport, e)
        return False

    logger.info("Sent email to %s via %s", to, transport)
    return True


def _send_smtp(to: str, subject: str, text: str, html: Optional[str]) -> None:
    msg = EmailMessage()
    msg["From"] = sender_address()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")

    host = settings.smtp_host
    if not host:  # email_transport() only picks SMTP when this is set
        raise RuntimeError("SMTP_HOST is not set")
    port = settings.smtp_port
    timeout = settings.smtp_timeout
    context = ssl.create_default_context()

    # Implicit TLS (usually port 465) takes precedence over STARTTLS.
    server: smtplib.SMTP
    if settings.smtp_ssl:
        server = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=timeout)

    with server:
        if not settings.smtp_ssl and settings.smtp_starttls:
            server.starttls(context=context)
        if settings.smtp_username and settings.smtp_password:
            server.login(settings.smtp_username, settings.smtp_password)
        server.send_message(msg)


def _send_sendgrid(to: str, subject: str, text: str, html: Optional[str]) -> None:
    # Imported here so projects that only use SMTP never load SendGrid.
    from sendgrid import SendGridAPIClient
    from sendgrid.helpers.mail import Mail

    message = Mail(
        from_email=sender_address(),
        to_emails=to,
        subject=subject,
        plain_text_content=text,
        html_content=html,
    )
    response = SendGridAPIClient(settings.sendgrid_api_key).send(message)
    if response.status_code != 202:  # 202 = Accepted for delivery
        raise RuntimeError(f"SendGrid returned HTTP {response.status_code}")
