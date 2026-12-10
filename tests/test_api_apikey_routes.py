"""Tests for GET /api/v1/apikeys/routes (routes selectable as API key permissions)."""

import pytest

EXPECTED_ROUTES = {
    ("/api/v1/ws/data-server", ("WEBSOCKET",)),
    ("/api/v1/configuration/files", ("GET",)),
    ("/api/v1/configuration/", ("GET",)),
    ("/api/v1/configuration/preview", ("POST",)),
    ("/api/v1/configuration/", ("POST",)),
    ("/api/v1/configuration/render-template", ("POST",)),
    ("/api/v1/configuration/verify-parser", ("POST",)),
    ("/api/v1/connection/serial-ports", ("GET",)),
    ("/api/v1/connection/cds-fields", ("GET",)),
    ("/api/v1/connection/check-port", ("GET",)),
    ("/api/v1/connection/stream", ("POST",)),
    ("/api/v1/modes/{mode_id}/activate", ("POST",)),
    ("/api/v1/configs/{config_id}/activate", ("POST",)),
}


@pytest.mark.asyncio
async def test_list_routes_returns_apikey_routes(client, auth_headers):
    # Regression for #53 (port of #51): on FastAPI >= 0.137, app.routes holds
    # _IncludedRouter objects instead of APIRoutes/APIWebSocketRoutes, and this
    # endpoint returned [].
    resp = await client.get("/api/v1/apikeys/routes", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    found = {(r["route"], tuple(sorted(r["methods"]))) for r in body}
    assert found == EXPECTED_ROUTES
    assert len(body) == len(EXPECTED_ROUTES)


@pytest.mark.asyncio
async def test_list_routes_requires_auth(client):
    resp = await client.get("/api/v1/apikeys/routes")
    assert resp.status_code == 401


# On main/dev the examples router is registered only in Development (#69); the
# openrvdas branches never register it.


@pytest.mark.asyncio
async def test_production_app_has_no_example_routes(client_with, auth_headers):
    client = await client_with(environment="Production")
    for path in ("/api/v1/examples", "/api/v1/examples/jwt_auth"):
        assert (await client.get(path, headers=auth_headers)).status_code == 404
    resp = await client.get("/api/v1/apikeys/routes", headers=auth_headers)
    assert resp.status_code == 200
    assert not [r for r in resp.json() if r["route"].startswith("/api/v1/examples")]


@pytest.mark.asyncio
async def test_development_app_has_no_example_routes_either(client_with, auth_headers):
    client = await client_with(environment="Development")
    resp = await client.get("/api/v1/examples/jwt_auth", headers=auth_headers)
    assert resp.status_code == 404
