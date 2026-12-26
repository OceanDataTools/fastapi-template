"""
AsyncFastAPIServerAPI against OpenRVDAS's ServerAPI contract
(server/server_api.py), through the real CRUD layer and database (#95, #108):

- get_modes() returns mode names;
- get_logger_config() returns the config as a dict;
- get_status() returns {timestamp: {logger_id: {...}}}, timestamps in epoch
  seconds, and with since_timestamp only reports after that time;
- get_message_log() returns (timestamp, source, user, log_level, message)
  tuples at or above log_level, oldest first; only the most recent without
  since_timestamp;
- set_active_mode(), set_active_logger_config() and touch_state() work
  whether they insert a logger's state or change it (#132);
- message_log() works without RETURNING, as on SQLite < 3.35 (#139);
- load_configuration() refuses a definition that gives a config to more than
  one logger, as OpenRVDAS's other backends do (OpenRVDAS #758, #140).
"""

import copy
import logging
import time

import pytest
from sqlalchemy import delete

from app.db.session import AsyncSessionLocal
from app.models_openrvdas import LogMessage

GYR1_ON = {
    "name": "gyr1-on",
    "readers": {"class": "UDPReader", "kwargs": {"port": 6224}},
    "writers": {"class": "TextFileWriter"},
}


def _cruise_definition():
    return {
        "cruise": {"id": "TEST"},
        "loggers": {
            "gyr1": {"configs": ["gyr1-off", "gyr1-on"]},
            "met": {"configs": ["met-off", "met-on"]},
        },
        "modes": {
            "off": {"gyr1": "gyr1-off", "met": "met-off"},
            "underway": {"gyr1": "gyr1-on", "met": "met-on"},
        },
        "default_mode": "off",
        "configs": {
            "gyr1-off": {"name": "gyr1-off"},
            "gyr1-on": GYR1_ON,
            "met-off": {"name": "met-off"},
            "met-on": {"name": "met-on", "readers": {}, "writers": {}},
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
        config = await server_api.get_logger_config("gyr1-on")
        assert isinstance(config, dict)
        assert config["readers"] == GYR1_ON["readers"]
        assert config["writers"] == GYR1_ON["writers"]

    @pytest.mark.asyncio
    async def test_get_logger_config_unknown_raises_key_error(self, server_api):
        with pytest.raises(KeyError):
            await server_api.get_logger_config("nope-on")


needs_one_logger_check = pytest.mark.skipif(
    __import__("async_fastapi_server_api").check_one_logger_per_config is None,
    reason="needs OpenRVDAS with check_one_logger_per_config (#834)",
)


@needs_one_logger_check
class TestOneLoggerPerConfig:

    @staticmethod
    async def _refused(server_api, definition, *phrases):
        with pytest.raises(ValueError) as e:
            await server_api.load_configuration(definition)
        for phrase in phrases:
            assert phrase in str(e.value)
        # Nothing was stored: the cruise loaded before is still there
        assert sorted(await server_api.get_modes()) == ["off", "underway"]
        assert await server_api.get_logger_config_name("gyr1", "underway") == "gyr1-on"

    @pytest.mark.asyncio
    async def test_shared_config_refused(self, server_api):
        definition = copy.deepcopy(_cruise_definition())
        definition["loggers"]["gyr1"]["configs"] = ["off", "gyr1-on"]
        definition["loggers"]["met"]["configs"] = ["off", "met-on"]
        definition["modes"]["off"] = {"gyr1": "off", "met": "off"}
        definition["configs"]["off"] = {"name": "off"}
        await self._refused(server_api, definition, "'off'", "gyr1-off, met-off")

    @pytest.mark.asyncio
    async def test_mode_giving_another_logger_s_config_refused(self, server_api):
        definition = copy.deepcopy(_cruise_definition())
        definition["modes"]["underway"]["gyr1"] = "met-on"
        await self._refused(server_api, definition, "'met-on'", "belongs to logger 'met'")


class TestChangingModesAndConfigs:
    """These failed with MissingGreenlet once _serialize() read last_checked,
    which the database fills in and SQLAlchemy then expires (#132)."""

    @pytest.mark.asyncio
    async def test_set_active_mode(self, server_api):
        await server_api.set_active_mode("underway")
        assert await server_api.get_active_mode() == "underway"
        assert await server_api.get_logger_config_name("gyr1") == "gyr1-on"

    @pytest.mark.asyncio
    async def test_set_active_mode_back_and_forth(self, server_api):
        """The second and third changes update rows the first created."""
        for mode in ("underway", "off", "underway"):
            await server_api.set_active_mode(mode)
            assert await server_api.get_active_mode() == mode
        assert await server_api.get_logger_config_name("met") == "met-on"

    @pytest.mark.asyncio
    async def test_set_active_logger_config(self, server_api):
        """get_logger_configs() gives each logger's current config, which
        is what logger_manager runs (get_logger_config_name() gives the
        mode's)."""
        for config in ("gyr1-on", "gyr1-off", "gyr1-on"):
            await server_api.set_active_logger_config("gyr1", config)
            assert (await server_api.get_logger_configs())["gyr1"]["name"] == config

    @pytest.mark.asyncio
    async def test_change_is_reported_by_get_status(self, server_api):
        since = time.time() - 1
        await server_api.set_active_logger_config("gyr1", "gyr1-on")
        status = await server_api.get_status(since_timestamp=since)
        configs = [s["config"] for report in status.values() for s in report.values()]
        assert "gyr1-on" in configs

    @pytest.mark.asyncio
    async def test_touch_state(self, server_api):
        from app.db import logger_config_state_crud

        await server_api.set_active_logger_config("gyr1", "gyr1-on")
        async with AsyncSessionLocal() as session:
            state = await logger_config_state_crud.touch_state(session, "gyr1")
            await session.commit()
        assert state["config_id"] == "gyr1-on"
        assert state["last_checked"] is not None


class TestGetStatus:

    @pytest.mark.asyncio
    async def test_latest_status_per_logger(self, server_api):
        await server_api.update_status(
            {
                "gyr1": {"config": "gyr1-off", "running": True, "pid": 123},
                "met": {"config": "met-off", "failed": True, "errors": ["boom"]},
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
        assert loggers["gyr1"]["config"] == "gyr1-off"
        assert loggers["gyr1"]["running"] is True
        assert loggers["gyr1"]["pid"] == 123
        assert loggers["met"]["failed"] is True

    @pytest.mark.asyncio
    async def test_unchanged_report_still_moves_the_time(self, server_api):
        report = {"gyr1": {"config": "gyr1-off", "running": True}}
        await server_api.update_status(report)
        first = max(await server_api.get_status())
        time.sleep(1.1)  # SQLite keeps whole seconds
        await server_api.update_status(report)
        assert max(await server_api.get_status()) > first

    @pytest.mark.asyncio
    async def test_since_timestamp(self, server_api):
        await server_api.update_status(
            {"gyr1": {"config": "gyr1-off", "running": True}}
        )

        earlier = await server_api.get_status(time.time() - 3600)
        assert "gyr1" in {lid for reports in earlier.values() for lid in reports}

        assert await server_api.get_status(time.time() + 3600) == {}

    @pytest.mark.asyncio
    async def test_since_is_strictly_after(self, server_api):
        await server_api.update_status(
            {"gyr1": {"config": "gyr1-off", "running": True}}
        )
        latest = await server_api.get_status()
        newest = max(latest)
        assert await server_api.get_status(newest) == {}


class TestGetMessageLog:

    @pytest.mark.asyncio
    async def test_message_log_without_returning(self, server_api, no_messages, no_returning):
        # SQLite < 3.35 (RHEL/Rocky 9) has no RETURNING, so the database's
        # timestamp isn't fetched with the INSERT; message_log() raised
        # MissingGreenlet reading it (#139)
        await server_api.message_log("CommandLine", "tester", logging.INFO, "started")
        messages = await server_api.get_message_log(source="CommandLine", log_level=logging.INFO)
        assert [m[4] for m in messages] == ["started"]
        assert isinstance(messages[0][0], float)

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
