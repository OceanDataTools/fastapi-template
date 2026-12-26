"""
Loading a cruise definition gives every logger its desired config, which is
what logger_manager runs (get_logger_configs), as OpenRVDAS's own backends do:

- a new load activates the default mode, and each logger gets its config
  in that mode (#101): on a cold load the loggers start, and on a switch to
  another cruise the old loggers are no longer configured, so they stop;
- a reload of the same file (preserve_mode) keeps the active mode if it
  still exists, and each logger's config if it's still one of that
  logger's; otherwise the logger gets the active mode's config (#102).
"""

import copy

import pytest


def _definition():
    return {
        "cruise": {"id": "TEST"},
        "loggers": {
            "gyr1": {"configs": ["gyr1-off", "gyr1-net"]},
            "met": {"configs": ["met-off", "met-net"]},
        },
        "modes": {
            "off": {"gyr1": "gyr1-off", "met": "met-off"},
            "underway": {"gyr1": "gyr1-net", "met": "met-net"},
        },
        "default_mode": "off",
        "configs": {
            "gyr1-off": {"name": "gyr1-off"},
            "gyr1-net": {"name": "gyr1-net", "readers": {}, "writers": {}},
            "met-off": {"name": "met-off"},
            "met-net": {"name": "met-net", "readers": {}, "writers": {}},
        },
    }


def _other_cruise():
    """A definition sharing no loggers with _definition()."""
    return {
        "cruise": {"id": "OTHER"},
        "loggers": {"s330": {"configs": ["s330-off", "s330-net"]}},
        "modes": {
            "port": {"s330": "s330-off"},
            "underway": {"s330": "s330-net"},
        },
        "default_mode": "underway",
        "configs": {
            "s330-off": {"name": "s330-off"},
            "s330-net": {"name": "s330-net", "readers": {}, "writers": {}},
        },
    }


async def _desired(server_api):
    """{logger: config name}, as logger_manager would run them."""
    configs = await server_api.get_logger_configs() or {}
    return {logger: config["name"] for logger, config in configs.items()}


async def _active_mode(server_api):
    return await server_api.get_active_mode()


@pytest.fixture
async def server_api():
    from async_fastapi_server_api import AsyncFastAPIServerAPI

    api = AsyncFastAPIServerAPI()
    yield api
    await api.delete_configuration()


class TestNewLoad:
    """#101"""

    @pytest.mark.asyncio
    async def test_cold_load_configures_every_logger(self, server_api):
        await server_api.load_configuration(_definition())
        assert await _active_mode(server_api) == "off"
        assert await _desired(server_api) == {"gyr1": "gyr1-off", "met": "met-off"}

    @pytest.mark.asyncio
    async def test_default_mode_s_configs(self, server_api):
        await server_api.load_configuration(_other_cruise())
        assert await _active_mode(server_api) == "underway"
        assert await _desired(server_api) == {"s330": "s330-net"}

    @pytest.mark.asyncio
    async def test_switching_cruises_replaces_the_loggers(self, server_api):
        await server_api.load_configuration(_definition())
        await server_api.set_active_mode("underway")

        await server_api.load_configuration(_other_cruise())
        # Only the new cruise's loggers: logger_manager stops gyr1 and met
        assert await _desired(server_api) == {"s330": "s330-net"}

    @pytest.mark.asyncio
    async def test_without_preserve_mode_a_reload_resets(self, server_api):
        await server_api.load_configuration(_definition())
        await server_api.set_active_mode("underway")

        await server_api.load_configuration(_definition())
        assert await _active_mode(server_api) == "off"
        assert await _desired(server_api) == {"gyr1": "gyr1-off", "met": "met-off"}


class TestReload:
    """#102"""

    @pytest.fixture
    async def underway_with_override(self, server_api):
        """Underway, with gyr1 switched off by hand."""
        await server_api.load_configuration(_definition())
        await server_api.set_active_mode("underway")
        await server_api.set_active_logger_config("gyr1", "gyr1-off")
        assert await _desired(server_api) == {"gyr1": "gyr1-off", "met": "met-net"}

    @pytest.mark.asyncio
    async def test_keeps_the_mode_and_a_logger_s_own_config(
        self, server_api, underway_with_override
    ):
        await server_api.load_configuration(_definition(), preserve_mode=True)
        assert await _active_mode(server_api) == "underway"
        assert await _desired(server_api) == {"gyr1": "gyr1-off", "met": "met-net"}

    @pytest.mark.asyncio
    async def test_preserve_mode_as_a_key_in_the_definition(
        self, server_api, underway_with_override
    ):
        # How Django's views ask for it
        definition = _definition()
        definition["preserve_mode"] = True
        await server_api.load_configuration(definition)
        assert await _active_mode(server_api) == "underway"
        assert await _desired(server_api) == {"gyr1": "gyr1-off", "met": "met-net"}

    @pytest.mark.asyncio
    async def test_a_config_that_s_gone_falls_back_to_the_mode(
        self, server_api, underway_with_override
    ):
        definition = _definition()
        definition["loggers"]["gyr1"]["configs"] = ["gyr1-idle", "gyr1-net"]
        definition["modes"]["off"]["gyr1"] = "gyr1-idle"
        del definition["configs"]["gyr1-off"]
        definition["configs"]["gyr1-idle"] = {"name": "gyr1-idle"}

        await server_api.load_configuration(definition, preserve_mode=True)
        assert await _desired(server_api) == {"gyr1": "gyr1-net", "met": "met-net"}

    @pytest.mark.asyncio
    async def test_a_mode_that_s_gone_falls_back_to_the_default(
        self, server_api, underway_with_override
    ):
        definition = _definition()
        definition["modes"]["sailing"] = definition["modes"].pop("underway")

        await server_api.load_configuration(definition, preserve_mode=True)
        assert await _active_mode(server_api) == "off"
        # gyr1's own choice is still valid; met's net config is too
        assert await _desired(server_api) == {"gyr1": "gyr1-off", "met": "met-net"}

    @pytest.mark.asyncio
    async def test_a_new_logger_gets_the_active_mode_s_config(
        self, server_api, underway_with_override
    ):
        definition = copy.deepcopy(_definition())
        definition["loggers"]["knud"] = {"configs": ["knud-off", "knud-net"]}
        definition["modes"]["off"]["knud"] = "knud-off"
        definition["modes"]["underway"]["knud"] = "knud-net"
        definition["configs"]["knud-off"] = {"name": "knud-off"}
        definition["configs"]["knud-net"] = {"name": "knud-net", "readers": {}}

        await server_api.load_configuration(definition, preserve_mode=True)
        # Underway, not the default mode's knud-off (Django's choice)
        assert (await _desired(server_api))["knud"] == "knud-net"

    @pytest.mark.asyncio
    async def test_a_removed_logger_is_no_longer_configured(
        self, server_api, underway_with_override
    ):
        definition = _definition()
        del definition["loggers"]["met"]
        for mode in definition["modes"].values():
            del mode["met"]
        del definition["configs"]["met-off"]
        del definition["configs"]["met-net"]

        await server_api.load_configuration(definition, preserve_mode=True)
        assert await _desired(server_api) == {"gyr1": "gyr1-off"}


class TestLoadEndpoint:
    """POST /configuration/ preserves only when it reloads the file that's
    loaded. The file is read and expanded by stubs, so these run without
    OpenRVDAS; the server API is the real one."""

    @pytest.fixture
    async def api_client(self, monkeypatch, tmp_path, client, server_api):
        import app.api.configuration as config_mod
        from app.deps import get_async_server_api

        path = tmp_path / "cruise.yaml"
        path.write_text("")
        files = {"local/a.yaml": _definition, "local/b.yaml": _other_cruise}
        loading = {}
        monkeypatch.setattr(config_mod, "_resolve_config_path", lambda _p: path)
        monkeypatch.setattr(config_mod, "_require_openrvdas", lambda: None)
        monkeypatch.setattr(config_mod, "read_config", lambda _p: None, raising=False)
        monkeypatch.setattr(
            config_mod,
            "expand_cruise_definition",
            lambda _cfg: files[loading["path"]](),
            raising=False,
        )

        # The client fixture mocks the server API; use the real one. Take
        # the app from the client: tests that rebuild the app replace
        # app.main.app, and importing tests.conftest can give a second copy.
        app = client._transport.app
        app.dependency_overrides[get_async_server_api] = lambda: server_api

        async def load(config_filepath, headers):
            loading["path"] = config_filepath
            resp = await client.post(
                "/api/v1/configuration/",
                params={"config_filepath": config_filepath},
                headers=headers,
            )
            assert resp.status_code == 200, resp.text

        return load

    @pytest.mark.asyncio
    async def test_reloading_the_same_file_preserves(
        self, api_client, server_api, auth_headers
    ):
        await api_client("local/a.yaml", auth_headers)
        await server_api.set_active_mode("underway")
        await server_api.set_active_logger_config("gyr1", "gyr1-off")

        await api_client("local/a.yaml", auth_headers)
        assert await _active_mode(server_api) == "underway"
        assert await _desired(server_api) == {"gyr1": "gyr1-off", "met": "met-net"}

    @pytest.mark.asyncio
    async def test_loading_another_file_starts_fresh(
        self, api_client, server_api, auth_headers
    ):
        await api_client("local/a.yaml", auth_headers)
        await server_api.set_active_mode("underway")

        await api_client("local/b.yaml", auth_headers)
        assert await _active_mode(server_api) == "underway"  # b's default
        assert await _desired(server_api) == {"s330": "s330-net"}
