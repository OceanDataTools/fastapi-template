"""
AsyncFastAPIServerAPI against OpenRVDAS's ServerAPI contract
(server/server_api.py), through the real CRUD layer and database (#95, #108):

- get_modes() returns mode names;
- get_logger_config() returns the config as a dict;
- get_status() returns {timestamp: {logger_id: {...}}}, timestamps in epoch
  seconds, and with since_timestamp only reports after that time;
- get_message_log() returns (timestamp, source, user, log_level, message)
  tuples at or above log_level, oldest first; only the most recent without
  since_timestamp.
"""

import logging
import time

import pytest
from sqlalchemy import delete

from app.db.session import AsyncSessionLocal
from app.models_openrvdas import LogMessage

GYR1_ON = {
    "name": "gyr1->on",
    "readers": {"class": "UDPReader", "kwargs": {"port": 6224}},
    "writers": {"class": "TextFileWriter"},
}


def _cruise_definition():
    return {
        "cruise": {"id": "TEST"},
        "loggers": {
            "gyr1": {"configs": ["gyr1->off", "gyr1->on"]},
            "met": {"configs": ["met->off", "met->on"]},
        },
        "modes": {
            "off": {"gyr1": "gyr1->off", "met": "met->off"},
            "underway": {"gyr1": "gyr1->on", "met": "met->on"},
        },
        "default_mode": "off",
        "configs": {
            "gyr1->off": {"name": "gyr1->off"},
            "gyr1->on": GYR1_ON,
            "met->off": {"name": "met->off"},
            "met->on": {"name": "met->on", "readers": {}, "writers": {}},
        },
    }


@pytest.fixture
async def server_api():
    from async_fastapi_server_api import AsyncFastAPIServerAPI

    api = AsyncFastAPIServerAPI()
    await api.load_configuration(_cruise_definition())
    yield api
    # Don't leave this cruise or its messages behind for other tests
    await api.delete_configuration()
    async with AsyncSessionLocal() as session:
        await session.execute(delete(LogMessage))
        await session.commit()


@pytest.fixture
async def no_messages():
    """Start with an empty message log."""
    async with AsyncSessionLocal() as session:
        await session.execute(delete(LogMessage))
        await session.commit()


class TestModesAndConfigs:

    @pytest.mark.asyncio
    async def test_get_modes_returns_names(self, server_api):
        assert sorted(await server_api.get_modes()) == ["off", "underway"]

    @pytest.mark.asyncio
    async def test_get_logger_config_returns_dict(self, server_api):
        config = await server_api.get_logger_config("gyr1->on")
        assert isinstance(config, dict)
        assert config["readers"] == GYR1_ON["readers"]
        assert config["writers"] == GYR1_ON["writers"]

    @pytest.mark.asyncio
    async def test_get_logger_config_unknown_raises_key_error(self, server_api):
        with pytest.raises(KeyError):
            await server_api.get_logger_config("nope->on")


class TestGetStatus:

    @pytest.mark.asyncio
    async def test_latest_status_per_logger(self, server_api):
        await server_api.update_status(
            {
                "gyr1": {"config": "gyr1->off", "running": True, "pid": 123},
                "met": {"config": "met->off", "failed": True, "errors": ["boom"]},
            }
        )
        status = await server_api.get_status()

        assert status, "no status returned"
        for timestamp in status:
            assert isinstance(timestamp, float)
            assert abs(timestamp - time.time()) < 3600
        loggers = {
            lid: info for reports in status.values() for lid, info in reports.items()
        }
        assert set(loggers) == {"gyr1", "met"}
        assert loggers["gyr1"]["config"] == "gyr1->off"
        assert loggers["gyr1"]["running"] is True
        assert loggers["gyr1"]["pid"] == 123
        assert loggers["met"]["failed"] is True

    @pytest.mark.asyncio
    async def test_unchanged_report_still_moves_the_time(self, server_api):
        report = {"gyr1": {"config": "gyr1->off", "running": True}}
        await server_api.update_status(report)
        first = max(await server_api.get_status())
        time.sleep(1.1)  # SQLite keeps whole seconds
        await server_api.update_status(report)
        assert max(await server_api.get_status()) > first

    @pytest.mark.asyncio
    async def test_since_timestamp(self, server_api):
        await server_api.update_status(
            {"gyr1": {"config": "gyr1->off", "running": True}}
        )

        earlier = await server_api.get_status(time.time() - 3600)
        assert "gyr1" in {lid for reports in earlier.values() for lid in reports}

        assert await server_api.get_status(time.time() + 3600) == {}

    @pytest.mark.asyncio
    async def test_since_is_strictly_after(self, server_api):
        await server_api.update_status(
            {"gyr1": {"config": "gyr1->off", "running": True}}
        )
        latest = await server_api.get_status()
        newest = max(latest)
        assert await server_api.get_status(newest) == {}


class TestGetMessageLog:

    @pytest.mark.asyncio
    async def test_at_or_above_level_oldest_first(self, server_api, no_messages):
        for level, text in [
            (logging.INFO, "info"),
            (logging.WARNING, "warning"),
            (logging.ERROR, "error"),
        ]:
            await server_api.message_log("logger_manager", "admin", level, text)

        messages = await server_api.get_message_log(
            log_level=logging.WARNING, since_timestamp=time.time() - 3600
        )
        assert [m[4] for m in messages] == ["warning", "error"]
        timestamp, source, user, level, text = messages[0]
        assert isinstance(timestamp, float)
        assert (source, user, level) == ("logger_manager", "admin", logging.WARNING)

    @pytest.mark.asyncio
    async def test_most_recent_without_since(self, server_api, no_messages):
        await server_api.message_log("logger_manager", "admin", logging.INFO, "first")
        await server_api.message_log("logger_manager", "admin", logging.INFO, "second")

        messages = await server_api.get_message_log(log_level=logging.DEBUG)
        assert [m[4] for m in messages] == ["second"]

    @pytest.mark.asyncio
    async def test_filters_by_source_and_user(self, server_api, no_messages):
        await server_api.message_log("logger_manager", "admin", logging.INFO, "a")
        await server_api.message_log("gyr1", "admin", logging.INFO, "b")
        await server_api.message_log("gyr1", "web", logging.INFO, "c")

        since = time.time() - 3600
        by_source = await server_api.get_message_log(
            source="gyr1", log_level=logging.DEBUG, since_timestamp=since
        )
        assert [m[4] for m in by_source] == ["b", "c"]
        by_user = await server_api.get_message_log(
            source="gyr1", user="web", log_level=logging.DEBUG, since_timestamp=since
        )
        assert [m[4] for m in by_user] == ["c"]

    @pytest.mark.asyncio
    async def test_nothing_after_since(self, server_api, no_messages):
        await server_api.message_log("logger_manager", "admin", logging.INFO, "old")
        assert (
            await server_api.get_message_log(
                log_level=logging.DEBUG, since_timestamp=time.time() + 3600
            )
            == []
        )
