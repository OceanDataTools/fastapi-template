"""
GET /api/v1/{configs,modes,loggers}/{id} answer 404 for an unknown id (#159).

The CRUD layer raises NoResultFound for an unknown id. get_logger caught it;
get_config and get_mode checked the return value instead, so the exception
escaped as a 500.
"""

import pytest

from app.db import config_crud, logger_crud, mode_crud
from app.models_openrvdas import Config, Logger, Mode


async def _seed(session):
    session.add(Logger(id="nf-logger"))
    await session.flush()
    session.add(Config(id="nf-logger-on", logger_id="nf-logger", config_json="{}"))
    session.add(Mode(id="nf-mode"))
    await session.flush()


async def _bust_caches():
    await logger_crud._invalidate()
    await config_crud._invalidate()
    await mode_crud._invalidate()


class TestUnknownIdIs404:

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "path, detail",
        [
            ("/api/v1/configs/no-such-config", "Config not found"),
            ("/api/v1/modes/no-such-mode", "Mode not found"),
            ("/api/v1/loggers/no-such-logger", "Logger not found"),
        ],
    )
    async def test_unknown_id(self, client, path, detail):
        resp = await client.get(path)
        assert resp.status_code == 404
        assert resp.json() == {"detail": detail}


class TestKnownIdIsFound:

    @pytest.mark.asyncio
    async def test_known_config_and_mode(self, client, db_session):
        async with db_session.begin():
            await _seed(db_session)
        await _bust_caches()

        resp = await client.get("/api/v1/configs/nf-logger-on")
        assert resp.status_code == 200
        assert resp.json()["id"] == "nf-logger-on"

        resp = await client.get("/api/v1/modes/nf-mode")
        assert resp.status_code == 200
        assert resp.json()["id"] == "nf-mode"
