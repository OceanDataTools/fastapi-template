"""
Other processes notice a change through the LastUpdate revision, which every
change increments in the database (#104). They compared LastUpdate's
timestamp before, and SQLite's has one-second resolution: a change within
the same second as one another process had already seen looked like no
change, so that process kept serving the old data, and a "stop this logger"
could be missed until some later, unrelated change.
"""

import pytest

from app.db import config_crud
from app.db.logger_config_state import LoggerConfigStateCRUD
from app.db.session import AsyncSessionLocal


def _definition():
    return {
        "cruise": {"id": "TEST"},
        "loggers": {"gyr1": {"configs": ["gyr1-off", "gyr1-net"]}},
        "modes": {"off": {"gyr1": "gyr1-off"}, "underway": {"gyr1": "gyr1-net"}},
        "default_mode": "off",
        "configs": {
            "gyr1-off": {"name": "gyr1-off"},
            "gyr1-net": {"name": "gyr1-net", "readers": {}, "writers": {}},
        },
    }


@pytest.fixture
async def server_api():
    from async_fastapi_server_api import AsyncFastAPIServerAPI

    api = AsyncFastAPIServerAPI()
    yield api
    if await api.get_configuration():
        await api.delete_configuration()


@pytest.mark.asyncio
async def test_every_change_increments_the_revision(server_api):
    from app.db.last_update import bump_revision, current_revision

    async with AsyncSessionLocal() as session:
        before = await current_revision(session) or 0

    for _ in range(3):
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await bump_revision(session)

    async with AsyncSessionLocal() as session:
        assert await current_revision(session) == before + 3


@pytest.mark.asyncio
async def test_a_change_increments_it_through_the_server_api(server_api):
    from app.db.last_update import current_revision

    await server_api.load_configuration(_definition())
    async with AsyncSessionLocal() as session:
        before = await current_revision(session)

    await server_api.set_active_logger_config("gyr1", "gyr1-net")
    await server_api.set_active_logger_config("gyr1", "gyr1-off")

    async with AsyncSessionLocal() as session:
        assert await current_revision(session) == before + 2


@pytest.mark.asyncio
async def test_another_process_sees_two_changes_in_one_second(server_api):
    """The issue's repro: a second cache, as in logger_manager's process,
    reads after the first change; the second follows at once."""
    other = LoggerConfigStateCRUD(config_crud)
    other._check_interval = -1  # check the revision on every read

    async def other_sees():
        async with AsyncSessionLocal() as session:
            latest = await other.get_latest_status_per_logger(session)
        return latest["gyr1"]["config_id"]

    await server_api.load_configuration(_definition())
    await server_api.set_active_logger_config("gyr1", "gyr1-net")
    assert await other_sees() == "gyr1-net"

    # Well within a second of the change above
    await server_api.set_active_logger_config("gyr1", "gyr1-off")
    assert await other_sees() == "gyr1-off"
