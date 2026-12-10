"""EXPOSE_API_DOCS: /docs, /redoc and /openapi.json (issue #70)."""

import pytest

DOC_PATHS = ("/docs", "/redoc", "/openapi.json")


async def _statuses(client) -> set:
    return {(await client.get(path)).status_code for path in DOC_PATHS}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "environment, expose, served",
    [
        ("Production", None, False),  # the default outside Development
        ("Development", None, True),  # the default in Development
        ("Production", True, True),
        ("Development", False, False),
    ],
)
async def test_api_docs(client_with, environment, expose, served):
    client = await client_with(environment=environment, expose_api_docs=expose)
    assert await _statuses(client) == ({200} if served else {404})


@pytest.mark.asyncio
async def test_api_still_works_without_docs(client_with):
    client = await client_with(environment="Production")
    resp = await client.get("/api/v1/auth/features")
    assert resp.status_code == 200


@pytest.mark.parametrize(
    "value, expected", [("", None), ("  ", None), ("true", True), ("false", False)]
)
def test_expose_api_docs_parsing(monkeypatch, value, expected):
    from app.config import Settings

    monkeypatch.setenv("EXPOSE_API_DOCS", value)
    assert Settings().expose_api_docs is expected
