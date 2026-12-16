"""
Per-logger data activity and deadman_seconds (OpenRVDAS #765):

- each logger's deadman_seconds is stored when a cruise definition is loaded
  and returned to logger_manager (get_loggers/get_logger) and the UI
  (GET /api/v1/loggers/);
- the data activity fields logger_manager adds to status:logger_status are
  passed on to the client.
"""

import pytest

from app.api.updates import _logger_status
from app.db import config_crud, logger_config_state_crud, logger_crud
from app.models_openrvdas import Logger


def _cruise_definition(deadman=None):
    """A two-logger cruise; deadman maps a logger to its deadman_seconds."""
    deadman = deadman or {}
    loggers = {}
    for name in ("gyr1", "met"):
        loggers[name] = {"configs": [f"{name}->off", f"{name}->on"]}
        if name in deadman:
            loggers[name]["deadman_seconds"] = deadman[name]
    return {
        "cruise": {"id": "TEST"},
        "loggers": loggers,
        "modes": {
            "off": {"gyr1": "gyr1->off", "met": "met->off"},
            "on": {"gyr1": "gyr1->on", "met": "met->on"},
        },
        "default_mode": "off",
        "configs": {
            "gyr1->off": {"name": "gyr1->off"},
            "gyr1->on": {"name": "gyr1->on", "readers": {}, "writers": {}},
            "met->off": {"name": "met->off"},
            "met->on": {"name": "met->on", "readers": {}, "writers": {}},
        },
    }


@pytest.fixture
async def server_api():
    from async_fastapi_server_api import AsyncFastAPIServerAPI

    api = AsyncFastAPIServerAPI()
    yield api
    # Don't leave this cruise's loggers behind for other tests
    await api.delete_configuration()


# ---------------------------------------------------------------------------
# deadman_seconds in the data store
# ---------------------------------------------------------------------------


class TestDeadmanSecondsHelper:

    @pytest.mark.parametrize(
        "value, expected",
        [
            (10, 10.0),
            (2.5, 2.5),
            ("7", 7.0),
            (None, None),
        ],
    )
    def test_valid_or_missing(self, value, expected):
        from async_fastapi_server_api import _deadman_seconds

        info = {"configs": []} if value is None else {"deadman_seconds": value}
        assert _deadman_seconds("gyr1", info) == expected

    @pytest.mark.parametrize("value", [0, -5, "soon", True, [10]])
    def test_invalid_is_dropped_with_a_warning(self, value, caplog):
        from async_fastapi_server_api import _deadman_seconds

        assert _deadman_seconds("gyr1", {"deadman_seconds": value}) is None
        assert "gyr1" in caplog.text


class TestDeadmanSecondsStored:

    @pytest.mark.asyncio
    async def test_round_trip(self, server_api):
        await server_api.load_configuration(_cruise_definition({"gyr1": 10}))

        loggers = await server_api.get_loggers()
        assert loggers["gyr1"]["deadman_seconds"] == 10.0
        assert loggers["met"]["deadman_seconds"] is None
        assert set(loggers["gyr1"]["configs"]) == {"gyr1->off", "gyr1->on"}

        assert (await server_api.get_logger("gyr1"))["deadman_seconds"] == 10.0

    @pytest.mark.asyncio
    async def test_invalid_value_still_loads(self, server_api):
        await server_api.load_configuration(_cruise_definition({"gyr1": -1}))
        assert (await server_api.get_loggers())["gyr1"]["deadman_seconds"] is None

    @pytest.mark.asyncio
    async def test_reload_replaces_value(self, server_api):
        await server_api.load_configuration(_cruise_definition({"gyr1": 10}))
        await server_api.load_configuration(_cruise_definition({"gyr1": 3}))
        assert (await server_api.get_loggers())["gyr1"]["deadman_seconds"] == 3.0


class TestLoggersEndpoint:

    @pytest.mark.asyncio
    async def test_list_includes_deadman_seconds(self, client, db_session):
        db_session.add_all(
            [Logger(id="dm_set", deadman_seconds=5.0), Logger(id="dm_unset")]
        )
        await db_session.commit()
        for crud in (logger_crud, config_crud, logger_config_state_crud):
            await crud._invalidate()
        try:
            resp = await client.get("/api/v1/loggers/")
            assert resp.status_code == 200
            by_id = {lg["id"]: lg for lg in resp.json()}
            assert by_id["dm_set"]["deadman_seconds"] == 5.0
            assert by_id["dm_unset"]["deadman_seconds"] is None
        finally:
            for logger_id in ("dm_set", "dm_unset"):
                await db_session.delete(await db_session.get(Logger, logger_id))
            await db_session.commit()
            await logger_crud._invalidate()


# ---------------------------------------------------------------------------
# status:logger_status passed on to the client
# ---------------------------------------------------------------------------


class TestLoggerStatusForwarding:

    def test_activity_fields_passed_on(self):
        readers = [{"records": 12, "seconds_since_data": 0.4, "eof": False}]
        info = {
            "config": "gyr1->on",
            "status": "RUNNING",
            "records": 12,
            "seconds_since_data": 0.4,
            "data_status": "OK",
            "readers": readers,
        }
        assert _logger_status(info) == info

    def test_not_running_passes_nones(self):
        info = {
            "config": "gyr1->off",
            "status": "EXITED",
            "records": None,
            "seconds_since_data": None,
            "data_status": None,
            "readers": None,
        }
        assert _logger_status(info) == info

    def test_older_logger_manager(self):
        """Without activity fields, the client gets what it always did."""
        assert _logger_status({"status": "RUNNING", "config": "gyr1->on"}) == {
            "status": "RUNNING",
            "config": "gyr1->on",
        }
        assert _logger_status({"status": "RUNNING"}) == {
            "status": "RUNNING",
            "config": None,
        }

    def test_unknown_fields_not_passed_on(self):
        out = _logger_status({"status": "RUNNING", "config": "c", "pid": 123})
        assert "pid" not in out
