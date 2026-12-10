"""Tests for outgoing email (app/mailer.py) and the password reset email.

SMTP and SendGrid are replaced with fakes; nothing touches the network.
"""

import logging

import pytest

from app import mailer
from app.config import settings
from app.utils import send_reset_email

TOKEN = "0123abcd-live-reset-token"


@pytest.fixture
def email_settings(monkeypatch):
    """Start every test with no email configured; tests opt in to a transport."""
    for name, value in {
        "email_from": None,
        "smtp_host": None,
        "smtp_port": 587,
        "smtp_username": None,
        "smtp_password": None,
        "smtp_starttls": True,
        "smtp_ssl": False,
        "sendgrid_api_key": None,
        "sendgrid_from_email": None,
        "environment": "Development",
    }.items():
        monkeypatch.setattr(settings, name, value)
    return monkeypatch


class FakeSMTP:
    """Stands in for smtplib.SMTP / SMTP_SSL and records what was done."""

    instances: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.implicit_tls = context is not None
        self.started_tls = False
        self.logged_in_as = None
        self.sent = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.started_tls = True

    def login(self, username, password):
        self.logged_in_as = (username, password)

    def send_message(self, msg):
        self.sent.append(msg)


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


def _body(msg, subtype):
    part = msg.get_body(preferencelist=(subtype,))
    return part.get_content() if part else None


# ---------------------------------------------------------------------------
# Transport selection
# ---------------------------------------------------------------------------


def test_no_transport_by_default(email_settings):
    assert mailer.email_transport() is None
    assert not mailer.email_configured()


def test_smtp_selected_when_host_set(email_settings):
    email_settings.setattr(settings, "smtp_host", "mail.example")
    email_settings.setattr(settings, "email_from", "noreply@example.org")
    assert mailer.email_transport() == "smtp"


def test_smtp_preferred_over_sendgrid(email_settings):
    email_settings.setattr(settings, "smtp_host", "mail.example")
    email_settings.setattr(settings, "sendgrid_api_key", "SG.key")
    email_settings.setattr(settings, "sendgrid_from_email", "noreply@example.org")
    assert mailer.email_transport() == "smtp"


def test_sendgrid_selected_with_key_and_sender(email_settings):
    email_settings.setattr(settings, "sendgrid_api_key", "SG.key")
    email_settings.setattr(settings, "sendgrid_from_email", "noreply@example.org")
    assert mailer.email_transport() == "sendgrid"


def test_sendgrid_sender_without_key_is_not_a_transport(email_settings):
    email_settings.setattr(settings, "sendgrid_from_email", "noreply@example.org")
    assert mailer.email_transport() is None


def test_no_transport_without_sender(email_settings):
    email_settings.setattr(settings, "smtp_host", "mail.example")
    assert mailer.email_transport() is None


def test_email_from_falls_back_to_sendgrid_sender(email_settings):
    email_settings.setattr(settings, "sendgrid_from_email", "sg@example.org")
    assert mailer.sender_address() == "sg@example.org"
    email_settings.setattr(settings, "email_from", "from@example.org")
    assert mailer.sender_address() == "from@example.org"


# ---------------------------------------------------------------------------
# SMTP
# ---------------------------------------------------------------------------


def test_smtp_message_and_starttls(email_settings, fake_smtp):
    email_settings.setattr(settings, "smtp_host", "mail.example")
    email_settings.setattr(settings, "email_from", "noreply@example.org")

    assert mailer.send_email("user@example.org", "Subj", "plain", "<p>html</p>")

    (server,) = fake_smtp.instances
    assert (server.host, server.port, server.timeout) == ("mail.example", 587, 10.0)
    assert server.started_tls and not server.implicit_tls
    assert server.logged_in_as is None  # no credentials configured
    (msg,) = server.sent
    assert msg["From"] == "noreply@example.org"
    assert msg["To"] == "user@example.org"
    assert msg["Subject"] == "Subj"
    assert _body(msg, "plain").strip() == "plain"
    assert _body(msg, "html").strip() == "<p>html</p>"


def test_smtp_login_only_with_both_credentials(email_settings, fake_smtp):
    email_settings.setattr(settings, "smtp_host", "mail.example")
    email_settings.setattr(settings, "email_from", "noreply@example.org")
    email_settings.setattr(settings, "smtp_username", "user")

    assert mailer.send_email("a@example.org", "s", "t")
    assert fake_smtp.instances[-1].logged_in_as is None

    email_settings.setattr(settings, "smtp_password", "secret")
    assert mailer.send_email("a@example.org", "s", "t")
    assert fake_smtp.instances[-1].logged_in_as == ("user", "secret")


def test_smtp_without_tls(email_settings, fake_smtp):
    email_settings.setattr(settings, "smtp_host", "mailpit")
    email_settings.setattr(settings, "smtp_port", 1025)
    email_settings.setattr(settings, "smtp_starttls", False)
    email_settings.setattr(settings, "email_from", "noreply@example.org")

    assert mailer.send_email("a@example.org", "s", "t")
    server = fake_smtp.instances[-1]
    assert server.port == 1025
    assert not server.started_tls and not server.implicit_tls


def test_smtp_implicit_tls_overrides_starttls(email_settings, fake_smtp):
    email_settings.setattr(settings, "smtp_host", "mail.example")
    email_settings.setattr(settings, "smtp_port", 465)
    email_settings.setattr(settings, "smtp_ssl", True)
    email_settings.setattr(settings, "email_from", "noreply@example.org")

    assert mailer.send_email("a@example.org", "s", "t")
    server = fake_smtp.instances[-1]
    assert server.implicit_tls and not server.started_tls


def test_smtp_failure_is_logged_and_returns_false(email_settings, monkeypatch, caplog):
    email_settings.setattr(settings, "smtp_host", "mail.example")
    email_settings.setattr(settings, "email_from", "noreply@example.org")

    def refuse(*args, **kwargs):
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(mailer.smtplib, "SMTP", refuse)
    with caplog.at_level(logging.ERROR, logger="app.mailer"):
        assert not mailer.send_email("a@example.org", "s", f"secret {TOKEN}")
    assert "connection refused" in caplog.text
    assert TOKEN not in caplog.text


# ---------------------------------------------------------------------------
# SendGrid
# ---------------------------------------------------------------------------


class FakeSendGrid:
    status_code = 202
    sent: list = []

    def __init__(self, api_key):
        self.api_key = api_key

    def send(self, message):
        FakeSendGrid.sent.append((self.api_key, message.get()))
        return self


def test_sendgrid_send(email_settings, monkeypatch):
    import sendgrid

    FakeSendGrid.sent = []
    monkeypatch.setattr(sendgrid, "SendGridAPIClient", FakeSendGrid)
    email_settings.setattr(settings, "sendgrid_api_key", "SG.key")
    email_settings.setattr(settings, "sendgrid_from_email", "noreply@example.org")

    assert mailer.send_email("a@example.org", "Subj", "plain", "<p>html</p>")
    ((api_key, payload),) = FakeSendGrid.sent
    assert api_key == "SG.key"
    assert payload["from"]["email"] == "noreply@example.org"
    assert payload["subject"] == "Subj"


def test_sendgrid_non_202_is_failure(email_settings, monkeypatch):
    import sendgrid

    class Rejecting(FakeSendGrid):
        status_code = 401

    monkeypatch.setattr(sendgrid, "SendGridAPIClient", Rejecting)
    email_settings.setattr(settings, "sendgrid_api_key", "SG.bad")
    email_settings.setattr(settings, "sendgrid_from_email", "noreply@example.org")
    assert not mailer.send_email("a@example.org", "s", "t")


# ---------------------------------------------------------------------------
# Password reset email: the token must never reach the logs outside Development
# ---------------------------------------------------------------------------


def test_reset_without_transport_logs_link_in_development(email_settings, caplog):
    with caplog.at_level(logging.WARNING):
        assert not send_reset_email("user@example.org", TOKEN)
    assert TOKEN in caplog.text


@pytest.mark.parametrize("environment", ["Production", "Staging"])
def test_reset_without_transport_hides_link_outside_development(
    email_settings, caplog, environment
):
    email_settings.setattr(settings, "environment", environment)
    with caplog.at_level(logging.DEBUG):
        assert not send_reset_email("user@example.org", TOKEN)
    assert TOKEN not in caplog.text
    assert "not sent" in caplog.text


@pytest.mark.parametrize("environment", ["Development", "Production"])
def test_reset_with_transport_never_logs_token(
    email_settings, fake_smtp, caplog, environment
):
    email_settings.setattr(settings, "environment", environment)
    email_settings.setattr(settings, "smtp_host", "mail.example")
    email_settings.setattr(settings, "email_from", "noreply@example.org")

    with caplog.at_level(logging.DEBUG):
        assert send_reset_email("user@example.org", TOKEN)
    assert TOKEN not in caplog.text

    (msg,) = fake_smtp.instances[-1].sent
    assert TOKEN in _body(msg, "plain")
    assert TOKEN in _body(msg, "html")


@pytest.mark.asyncio
async def test_forgot_password_delivers_email_over_smtp(
    email_settings, fake_smtp, client_with
):
    email_settings.setattr(settings, "smtp_host", "mailpit")
    email_settings.setattr(settings, "smtp_port", 1025)
    email_settings.setattr(settings, "smtp_starttls", False)
    email_settings.setattr(settings, "email_from", "noreply@example.org")
    # The reset routes exist only when email is configured, so build the app now.
    client = await client_with()

    resp = await client.post(
        "/api/v1/auth/forgot-password", json={"email": "admin@test.example"}
    )
    assert resp.status_code == 200

    (server,) = fake_smtp.instances
    (msg,) = server.sent
    assert msg["To"] == "admin@test.example"
    assert "/reset-password?token=" in _body(msg, "plain")
