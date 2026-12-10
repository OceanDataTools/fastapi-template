"""Tests for the optional auth features (#61): self-registration and password
reset are registered only when enabled, GET /api/v1/auth/features reports
them, and GET /api/v1/users/available is public only while registration is on.
"""

import pytest

from app.api.users import availability_limiter

NO_EMAIL = {
    "email_from": None,
    "smtp_host": None,
    "sendgrid_api_key": None,
    "sendgrid_from_email": None,
}
SMTP = {**NO_EMAIL, "smtp_host": "mail.example", "email_from": "noreply@example.org"}

REGISTER = "/api/v1/auth/register"
RESET_PATHS = ("/api/v1/auth/forgot-password", "/api/v1/auth/reset-password")


@pytest.fixture(autouse=True)
def _fresh_rate_limit():
    availability_limiter.reset()
    yield
    availability_limiter.reset()


async def _paths(client) -> set:
    return set((await client.get("/openapi.json")).json()["paths"])


def _new_user(name="feat_user"):
    return {
        "username": name,
        "full_name": "Feature Test",
        "email": f"{name}@test.example",
        "password": "pw-123456",
    }


# ---------------------------------------------------------------------------
# Which routes exist
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_defaults_have_no_registration_or_reset(client_with):
    client = await client_with(**NO_EMAIL)

    assert (await client.post(REGISTER, json=_new_user("feat_off"))).status_code == 404
    for path in RESET_PATHS:
        assert (await client.post(path, json={})).status_code == 404

    paths = await _paths(client)
    assert REGISTER not in paths
    assert not paths.intersection(RESET_PATHS)
    assert "/api/v1/auth/token" in paths  # login is always there

    features = (await client.get("/api/v1/auth/features")).json()
    assert features == {"self_register": False, "password_reset": False}


@pytest.mark.asyncio
async def test_self_register_on(client_with):
    client = await client_with(allow_self_register=True, **NO_EMAIL)

    assert REGISTER in await _paths(client)
    resp = await client.post(REGISTER, json=_new_user("feat_on"))
    assert resp.status_code == 201
    assert (await client.get("/api/v1/auth/features")).json()["self_register"] is True


@pytest.mark.parametrize(
    "allow, email, expected",
    [
        (True, NO_EMAIL, False),  # allowed, but no way to send the email
        (False, SMTP, False),  # email works, but reset turned off
        (True, SMTP, True),
    ],
)
@pytest.mark.asyncio
async def test_password_reset_needs_setting_and_email(
    client_with, allow, email, expected
):
    client = await client_with(allow_password_reset=allow, **email)

    paths = await _paths(client)
    assert (
        set(RESET_PATHS) <= paths if expected else not paths.intersection(RESET_PATHS)
    )
    features = (await client.get("/api/v1/auth/features")).json()
    assert features["password_reset"] is expected


@pytest.mark.asyncio
async def test_features_endpoint_is_public_and_only_booleans(client_with):
    client = await client_with(allow_self_register=True, **SMTP)
    resp = await client.get("/api/v1/auth/features")  # no auth header
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"self_register", "password_reset"}
    assert all(isinstance(v, bool) for v in body.values())
    assert "mail.example" not in resp.text and "noreply" not in resp.text


# ---------------------------------------------------------------------------
# GET /api/v1/users/available
# ---------------------------------------------------------------------------

AVAILABLE = "/api/v1/users/available"


@pytest.mark.asyncio
async def test_availability_needs_login_when_registration_off(
    client_with, auth_headers
):
    client = await client_with(allow_self_register=False)

    anon = await client.get(AVAILABLE, params={"username": "admin"})
    assert anon.status_code == 401

    # The profile page (logged in) can still check a new email.
    resp = await client.get(
        AVAILABLE, params={"email": "someone-new@test.example"}, headers=auth_headers
    )
    assert resp.status_code == 200
    assert resp.json() == {"available": True}


@pytest.mark.asyncio
async def test_availability_public_when_registration_on(client_with):
    client = await client_with(allow_self_register=True)
    resp = await client.get(AVAILABLE, params={"username": "admin"})
    assert resp.status_code == 200
    assert resp.json() == {"available": False}


@pytest.mark.asyncio
async def test_public_availability_is_rate_limited(client_with, auth_headers):
    client = await client_with(
        allow_self_register=True, availability_rate_limit_per_minute=3
    )
    statuses = [
        (await client.get(AVAILABLE, params={"username": f"u{i}xx"})).status_code
        for i in range(4)
    ]
    assert statuses == [200, 200, 200, 429]

    # Logged-in users aren't limited.
    resp = await client.get(
        AVAILABLE, params={"username": "u9xx"}, headers=auth_headers
    )
    assert resp.status_code == 200


def test_rate_limiter_window_slides():
    from starlette.requests import Request

    from app.ratelimit import RateLimiter

    now = [1000.0]
    limiter = RateLimiter(lambda: 2, clock=lambda: now[0])
    request = Request({"type": "http", "client": ("10.0.0.1", 1234), "headers": []})

    limiter.check(request)
    limiter.check(request)
    with pytest.raises(Exception) as exc:
        limiter.check(request)
    assert exc.value.status_code == 429
    assert exc.value.headers["Retry-After"] == "61"

    now[0] += 61  # the window has passed
    limiter.check(request)
