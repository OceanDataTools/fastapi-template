"""
Logger status after the move to the ActivityWriter (#126, OpenRVDAS #808):

- status:logger_status is passed on to the client as status and config only;
  data activity arrives separately as logger_activity messages
  (tests/test_updates_activity.py);
- loggers no longer carry a deadman_seconds of their own, and a cruise
  definition that still gives one loads with the key ignored.
"""

import pytest

from app.api.updates import _logger_status
from app.models_openrvdas import Logger


def _cruise_definition(**gyr1_extra):
    """A two-logger cruise; gyr1_extra is added to gyr1's logger entry."""
    return {
        "cruise": {"id": "TEST"},
        "loggers": {
            "gyr1": {"configs": ["gyr1->off", "gyr1->on"], **gyr1_extra},
            "met": {"configs": ["met->off", "met->on"]},
        },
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
    if await api.get_configuration() is not None:
        await api.delete_configuration()


# ---------------------------------------------------------------------------
# status:logger_status passed on to the client
# ---------------------------------------------------------------------------


class TestLoggerStatusForwarding:

    def test_status_and_config(self):
        assert _logger_status({"status": "RUNNING", "config": "gyr1->on"}) == {
            "status": "RUNNING",
            "config": "gyr1->on",
        }

    def test_missing_config_is_none(self):
        assert _logger_status({"status": "EXITED"}) == {
            "status": "EXITED",
            "config": None,
        }

    def test_old_activity_fields_not_passed_on(self):
        """An older logger_manager's activity fields are dropped."""
        info = {
            "status": "RUNNING",
            "config": "gyr1->on",
            "records": 12,
            "seconds_since_data": 0.4,
            "data_status": "OK",
            "readers": [{"records": 12}],
            "pid": 123,
        }
        assert _logger_status(info) == {"status": "RUNNING", "config": "gyr1->on"}


# ---------------------------------------------------------------------------
# No per-logger deadman_seconds
# ---------------------------------------------------------------------------


class TestNoLoggerDeadmanSeconds:

    def test_model_has_no_column(self):
        assert "deadman_seconds" not in Logger.__table__.columns

    async def test_leftover_key_is_ignored(self, server_api):
        await server_api.load_configuration(_cruise_definition(deadman_seconds=10))
        assert set(await server_api.get_loggers()) == {"gyr1", "met"}
        assert "deadman_seconds" not in await server_api.get_logger("gyr1")
        assert "deadman_seconds" not in (await server_api.get_loggers())["gyr1"]

    async def test_loggers_endpoint_has_no_field(self, server_api, client):
        await server_api.load_configuration(_cruise_definition())
        resp = await client.get("/api/v1/loggers/")
        assert resp.status_code == 200, resp.text
        assert resp.json(), "expected the loaded loggers"
        assert all("deadman_seconds" not in logger for logger in resp.json())
