"""
Cruise metadata in a loaded definition (#107): the cruise block and its
dates are optional, dates may be strings, dates or datetimes, a definition
without dates clears the previous one's, and a malformed value is refused
with a 400 rather than a server error.
"""

from datetime import date, datetime, timezone

import pytest


def _definition(cruise="omit"):
    """A one-logger definition; cruise is its cruise block, or "omit"."""
    definition = {
        "loggers": {"gyr1": {"configs": ["gyr1->off"]}},
        "modes": {"off": {"gyr1": "gyr1->off"}},
        "default_mode": "off",
        "configs": {"gyr1->off": {"name": "gyr1->off"}},
    }
    if cruise != "omit":
        definition["cruise"] = cruise
    return definition


@pytest.fixture
async def server_api():
    from async_fastapi_server_api import AsyncFastAPIServerAPI

    api = AsyncFastAPIServerAPI()
    yield api
    if await api.get_configuration() is not None:  # nothing to delete otherwise
        await api.delete_configuration()


class TestCruiseDateParsing:

    @pytest.mark.parametrize(
        "value, expected",
        [
            (None, None),
            ("", None),
            ("2026-01-05", datetime(2026, 1, 5, tzinfo=timezone.utc)),
            (" 2026-01-05 ", datetime(2026, 1, 5, tzinfo=timezone.utc)),
            (date(2026, 1, 5), datetime(2026, 1, 5, tzinfo=timezone.utc)),
            (
                datetime(2026, 1, 5, 12, 30),
                datetime(2026, 1, 5, 12, 30, tzinfo=timezone.utc),
            ),
            ("2026-01-05T12:30:00Z", datetime(2026, 1, 5, 12, 30, tzinfo=timezone.utc)),
        ],
    )
    def test_accepted(self, value, expected):
        from async_fastapi_server_api import _cruise_date

        assert _cruise_date("start", value) == expected

    @pytest.mark.parametrize("value", ["soon", "05/01/2026", 2026, ["2026-01-05"]])
    def test_rejected(self, value):
        from async_fastapi_server_api import _cruise_date

        with pytest.raises(ValueError, match="start"):
            _cruise_date("start", value)


class TestLoadCruiseMetadata:

    @pytest.mark.asyncio
    async def test_id_only_fresh_database(self, server_api):
        await server_api.load_configuration(_definition({"id": "NBP1406"}))
        config = await server_api.get_configuration()
        assert config["id"] == "NBP1406"
        assert config["start"] is None
        assert config["end"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cruise", ["omit", None, {}])
    async def test_no_cruise_block(self, server_api, cruise):
        await server_api.load_configuration(_definition(cruise))
        config = await server_api.get_configuration()
        assert config["id"] == "Cruise"
        assert config["start"] is None

    @pytest.mark.asyncio
    async def test_unquoted_yaml_dates(self, server_api):
        """YAML gives start: 2026-01-05 as a datetime.date"""
        await server_api.load_configuration(
            _definition({"id": "C", "start": date(2026, 1, 5), "end": date(2026, 2, 1)})
        )
        config = await server_api.get_configuration()
        assert (config["start"], config["end"]) == ("2026-01-05", "2026-02-01")

    @pytest.mark.asyncio
    async def test_undated_definition_clears_previous_dates(self, server_api):
        await server_api.load_configuration(
            _definition(
                {
                    "id": "FIRST",
                    "start": "2026-01-05",
                    "end": "2026-02-01",
                    "config_filename": "local/first.yaml",
                }
            )
        )
        await server_api.load_configuration(_definition({"id": "SECOND"}))
        config = await server_api.get_configuration()
        assert config["id"] == "SECOND"
        assert config["start"] is None
        assert config["end"] is None
        assert config["config_filename"] is None

    @pytest.mark.asyncio
    async def test_numeric_id_stored_as_text(self, server_api):
        await server_api.load_configuration(_definition({"id": 1406}))
        assert (await server_api.get_configuration())["id"] == "1406"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "cruise",
        [
            {"id": "C", "start": "soon"},
            {"id": "C", "start": "2026-02-01", "end": "2026-01-05"},
            "NBP1406",
        ],
    )
    async def test_malformed_raises_value_error_and_loads_nothing(
        self, server_api, cruise
    ):
        with pytest.raises(ValueError):
            await server_api.load_configuration(_definition(cruise))
        assert await server_api.get_configuration() is None


class TestLoadEndpoint:
    """The load endpoint, with the file read and expanded by stubs, so these
    run without OpenRVDAS."""

    @pytest.fixture
    def definition(self, monkeypatch, tmp_path):
        import app.api.configuration as config_mod

        path = tmp_path / "cruise.yaml"
        path.write_text("")
        holder = {}
        monkeypatch.setattr(config_mod, "_resolve_config_path", lambda _p: path)
        monkeypatch.setattr(config_mod, "_require_openrvdas", lambda: None)
        monkeypatch.setattr(
            config_mod, "read_config", lambda _p: holder["cfg"], raising=False
        )
        monkeypatch.setattr(
            config_mod, "expand_cruise_definition", lambda cfg: cfg, raising=False
        )
        return holder

    @pytest.mark.asyncio
    async def test_no_cruise_block_loads(self, client, auth_headers, definition):
        definition["cfg"] = _definition()
        resp = await client.post(
            "/api/v1/configuration/",
            params={"config_filepath": "local/cruise.yaml"},
            headers=auth_headers,
        )
        assert resp.status_code == 200, resp.text
        assert definition["cfg"]["cruise"] == {"config_filename": "local/cruise.yaml"}

    @pytest.mark.asyncio
    async def test_cruise_not_a_mapping_is_400(self, client, auth_headers, definition):
        definition["cfg"] = _definition("NBP1406")
        resp = await client.post(
            "/api/v1/configuration/",
            params={"config_filepath": "local/cruise.yaml"},
            headers=auth_headers,
        )
        assert resp.status_code == 400
        assert "cruise" in resp.json()["detail"]
