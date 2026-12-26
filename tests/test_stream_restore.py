"""
A connection stream that pauses a logger puts it back afterwards only if
nothing changed the logger while the stream ran (#105). Before, the restore
overwrote whatever an operator, a mode change or a load had set meanwhile.
"""

import pytest


def _definition():
    return {
        "cruise": {"id": "TEST"},
        "loggers": {
            "gyr1": {"configs": ["gyr1-off", "gyr1-net", "gyr1-file"]},
            "met": {"configs": ["met-off", "met-net"]},
        },
        "modes": {
            "off": {"gyr1": "gyr1-off", "met": "met-off"},
            "underway": {"gyr1": "gyr1-net", "met": "met-net"},
        },
        "default_mode": "underway",
        "configs": {
            "gyr1-off": {"name": "gyr1-off"},
            "gyr1-net": {"name": "gyr1-net", "readers": {}, "writers": {}},
            "gyr1-file": {"name": "gyr1-file", "readers": {}, "writers": {}},
            "met-off": {"name": "met-off"},
            "met-net": {"name": "met-net", "readers": {}, "writers": {}},
        },
    }


async def _desired(server_api, logger_id):
    configs = await server_api.get_logger_configs() or {}
    return configs[logger_id]["name"]


@pytest.fixture
async def server_api():
    from async_fastapi_server_api import AsyncFastAPIServerAPI

    api = AsyncFastAPIServerAPI()
    await api.load_configuration(_definition())
    yield api
    if await api.get_configuration():
        await api.delete_configuration()


class TestRestoreLoggerConfig:
    @pytest.fixture
    async def paused(self, server_api):
        """gyr1 paused, as a stream does; the state the pause created."""
        state = await server_api.set_active_logger_config("gyr1", "gyr1-off")
        assert await _desired(server_api, "gyr1") == "gyr1-off"
        return state

    @pytest.mark.asyncio
    async def test_restores_when_unchanged(self, server_api, paused):
        assert await server_api.restore_logger_config("gyr1", "gyr1-net", paused)
        assert await _desired(server_api, "gyr1") == "gyr1-net"

    @pytest.mark.asyncio
    async def test_a_status_report_isn_t_a_change(self, server_api, paused):
        # logger_manager reports on the paused config all along
        await server_api.update_status(
            {"gyr1": {"config": "gyr1-off", "running": True, "pid": 123}}
        )
        assert await server_api.restore_logger_config("gyr1", "gyr1-net", paused)
        assert await _desired(server_api, "gyr1") == "gyr1-net"

    @pytest.mark.asyncio
    async def test_another_config_stands(self, server_api, paused):
        await server_api.set_active_logger_config("gyr1", "gyr1-file")
        assert not await server_api.restore_logger_config("gyr1", "gyr1-net", paused)
        assert await _desired(server_api, "gyr1") == "gyr1-file"

    @pytest.mark.asyncio
    async def test_choosing_off_again_stands(self, server_api, paused):
        # An operator turning the paused logger off on purpose
        await server_api.set_active_logger_config("gyr1", "gyr1-off")
        assert not await server_api.restore_logger_config("gyr1", "gyr1-net", paused)
        assert await _desired(server_api, "gyr1") == "gyr1-off"

    @pytest.mark.asyncio
    async def test_a_mode_change_stands(self, server_api, paused):
        await server_api.set_active_mode("off")
        assert not await server_api.restore_logger_config("gyr1", "gyr1-net", paused)
        assert await _desired(server_api, "gyr1") == "gyr1-off"

    @pytest.mark.asyncio
    async def test_a_load_stands(self, server_api, paused):
        await server_api.load_configuration(_definition())
        assert not await server_api.restore_logger_config("gyr1", "gyr1-file", paused)
        assert await _desired(server_api, "gyr1") == "gyr1-net"

    @pytest.mark.asyncio
    async def test_another_logger_s_change_doesn_t_matter(self, server_api, paused):
        await server_api.set_active_logger_config("met", "met-off")
        assert await server_api.restore_logger_config("gyr1", "gyr1-net", paused)
        assert await _desired(server_api, "gyr1") == "gyr1-net"


class TestStreamEndpoint:
    """POST /connection/stream with the real server API; the stream itself
    is a stub, which can change the logger while it "runs"."""

    @pytest.fixture
    def stream(self, monkeypatch, client, server_api, auth_headers):
        import app.api.connection as conn_mod
        from app.deps import get_async_server_api

        monkeypatch.setattr(conn_mod, "_PORT_RELEASE_WAIT", 0)
        during = {}

        async def fake_stream(_key, _url, _duration):
            if "change" in during:
                await during["change"]()
            yield conn_mod._sse({"type": "message", "data": "x"})

        monkeypatch.setattr(conn_mod, "_stream_cds", fake_stream)
        # Take the app from the client (see test_load_modes)
        client._transport.app.dependency_overrides[get_async_server_api] = (
            lambda: server_api
        )

        async def run(change=None):
            if change:
                during["change"] = change
            resp = await client.post(
                "/api/v1/connection/stream",
                params={
                    "conn_type": "cds",
                    "cds_key": "gyr1:heading",
                    "duration": 1,
                    "logger_to_pause": "gyr1",
                    "off_config_id": "gyr1-off",
                    "restore_config_id": "gyr1-net",
                },
                headers=auth_headers,
            )
            assert resp.status_code == 200, resp.text
            assert '"done"' in resp.text, resp.text

        return run

    @pytest.mark.asyncio
    async def test_restores_the_logger(self, stream, server_api):
        await stream()
        assert await _desired(server_api, "gyr1") == "gyr1-net"

    @pytest.mark.asyncio
    async def test_a_change_during_the_stream_stands(self, stream, server_api):
        async def operator_switches_gyr1():
            await server_api.set_active_logger_config("gyr1", "gyr1-file")

        await stream(change=operator_switches_gyr1)
        assert await _desired(server_api, "gyr1") == "gyr1-file"

    @pytest.mark.asyncio
    async def test_a_mode_change_during_the_stream_stands(self, stream, server_api):
        async def mode_change():
            await server_api.set_active_mode("off")

        await stream(change=mode_change)
        assert await _desired(server_api, "gyr1") == "gyr1-off"
