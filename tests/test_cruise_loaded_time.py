"""
Loading a cruise definition stamps the cruise's loaded_time, also when a
cruise is already loaded (fastapi-template #98). OpenRVDAS's logger_manager
compares loaded_time with the last one it saw to notice that a definition
was (re)loaded, so it must move forward on every load.
"""

import asyncio
from datetime import datetime

import pytest


def _date(year, month, day):
    """A cruise date in the format the server API parses, which depends on
    whether OpenRVDAS is importable (it isn't in this repo's CI)."""
    from async_fastapi_server_api import DATE_FORMAT

    return datetime(year, month, day).strftime(DATE_FORMAT)


def _cruise_definition(cruise_id="TEST", logger="gyr1"):
    return {
        "cruise": {
            "id": cruise_id,
            "start": _date(2019, 7, 1),
            "end": _date(2019, 12, 31),
            "config_filename": f"test/{cruise_id}.yaml",
        },
        "loggers": {logger: {"configs": [f"{logger}->off"]}},
        "modes": {"off": {logger: f"{logger}->off"}},
        "default_mode": "off",
        "configs": {f"{logger}->off": {"name": f"{logger}->off"}},
    }


def _timestamp(value):
    """loaded_time as logger_manager reads it."""
    assert isinstance(value, datetime)
    return datetime.timestamp(value)


@pytest.fixture
async def server_api():
    from async_fastapi_server_api import AsyncFastAPIServerAPI

    api = AsyncFastAPIServerAPI()
    yield api
    await api.delete_configuration()


async def test_reload_moves_loaded_time_forward(server_api):
    await server_api.load_configuration(_cruise_definition())
    first = _timestamp((await server_api.get_configuration())["loaded_time"])

    await asyncio.sleep(0.05)
    await server_api.load_configuration(_cruise_definition())
    second = _timestamp((await server_api.get_configuration())["loaded_time"])

    assert second > first


async def test_loading_a_different_definition_moves_loaded_time_forward(server_api):
    await server_api.load_configuration(_cruise_definition("FIRST", "gyr1"))
    first = _timestamp((await server_api.get_configuration())["loaded_time"])

    await asyncio.sleep(0.05)
    await server_api.load_configuration(_cruise_definition("SECOND", "knud"))
    cruise = await server_api.get_configuration()

    assert cruise["id"] == "SECOND"
    assert _timestamp(cruise["loaded_time"]) > first
