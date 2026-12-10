"""COOKIE_SECURE: the Secure flag on the refresh-token cookie (issue #92)."""

import uuid

import pytest

from app.scripts import users as cli

PASSWORD = "cookie-test-password"


async def _login_cookie(client, session) -> str:
    username = f"cs_{uuid.uuid4().hex[:8]}"
    await cli.add_user(
        session,
        username=username,
        email=f"{username}@test.example",
        password=PASSWORD,
        roles=["user"],
    )
    resp = await client.post(
        "/api/v1/auth/token", data={"username": username, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return resp.headers["set-cookie"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "environment, cookie_secure, secure",
    [
        ("Production", None, True),  # the default in Production
        ("Development", None, False),  # the default elsewhere
        ("Production", False, False),  # Production over plain HTTP
        ("Development", True, True),
    ],
)
async def test_refresh_cookie_secure_flag(
    client_with, db_session, environment, cookie_secure, secure
):
    client = await client_with(environment=environment, cookie_secure=cookie_secure)
    cookie = await _login_cookie(client, db_session)
    assert cookie.startswith("refresh_token=")
    assert ("; secure" in cookie) is secure
    # The rest of the cookie doesn't change.
    assert "httponly" in cookie and "samesite=strict" in cookie


@pytest.mark.parametrize(
    "value, expected", [("", None), ("  ", None), ("true", True), ("false", False)]
)
def test_cookie_secure_parsing(monkeypatch, value, expected):
    from app.config import Settings

    monkeypatch.setenv("COOKIE_SECURE", value)
    assert Settings().cookie_secure is expected
