"""
Test Connection (fastapi-template #64): readers are built under OpenRVDAS's
connection_test_allowed rules (openrvdas #767), a serial port a running
logger reads is refused and a shared UDP port gets a warning, the reader
loop ends on None with "eof", stopping releases the reader's port, the
record queue is capped, and GET /test-connection/readers lists what can be
tested.

Most tests use fake readers, so they run without OpenRVDAS (as in this
repo's CI); the ones marked needs_openrvdas build real readers.
"""

import asyncio
import socket
import threading
import time

import pytest
from starlette.testclient import TestClient

import app.api.test_connection as tc

needs_openrvdas = pytest.mark.skipif(
    not tc._OPENRVDAS_AVAILABLE, reason="needs OpenRVDAS importable"
)


# ---------------------------------------------------------------------------
# Fakes and helpers
# ---------------------------------------------------------------------------


class ListReader:
    """Returns its records, then None."""

    def __init__(self, records):
        self.records = list(records)
        self.reads = 0

    def read(self):
        self.reads += 1
        return self.records.pop(0) if self.records else None


class BlockingReader:
    """Blocks in read() until it's closed, as a serial or UDP read waiting
    for data does."""

    def __init__(self):
        self.closed = threading.Event()

    def read(self):
        self.closed.wait()
        return None

    def close(self):
        self.closed.set()


class FakeSerial:
    def __init__(self):
        self.calls = []

    def cancel_read(self):
        self.calls.append("cancel_read")

    def close(self):
        self.calls.append("close")


@pytest.fixture
def ws_client(monkeypatch):
    """A sync client for the WebSocket, logged in, with the reader the test
    sets as built and no running loggers."""
    from app.deps import get_async_session
    from app.main import app
    from tests.conftest import _override_get_session

    built = {}

    def build(spec):
        if "error" in built:
            raise built["error"]
        return built["reader"]

    async def no_port_problems(_spec):
        return built.get("port_error"), built.get("port_warnings", [])

    monkeypatch.setattr(tc, "_build_reader", build)
    monkeypatch.setattr(tc, "_port_problems", no_port_problems)
    app.dependency_overrides[get_async_session] = _override_get_session
    yield TestClient(app, raise_server_exceptions=False), built
    app.dependency_overrides.pop(get_async_session, None)


def _run(client, access_token, stop_after=None, config_yaml="class: Anything\n"):
    """Start a test; return every message until "stopped". With stop_after,
    send stop after that many records."""
    messages = []
    with client.websocket_connect(
        f"/api/v1/ws/test-connection?token={access_token}"
    ) as ws:
        ws.send_json({"action": "start", "config_yaml": config_yaml})
        records = 0
        while True:
            msg = ws.receive_json()
            messages.append(msg)
            if msg.get("type") == "record":
                records += 1
                if stop_after is not None and records == stop_after:
                    ws.send_json({"action": "stop"})
            if msg == {"type": "status", "message": "stopped"} or (
                msg.get("type") == "error" and records == 0
                and not any(m.get("message") == "started" for m in messages)
            ):
                break
    return messages


def _free_udp_port():
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def _statuses(messages):
    return [m["message"] for m in messages if m.get("type") == "status"]


# ---------------------------------------------------------------------------
# The reader loop
# ---------------------------------------------------------------------------


class TestReaderLoop:
    def test_none_ends_the_run_with_eof(self, ws_client, access_token):
        client, built = ws_client
        reader = ListReader(["a", "b"])
        built["reader"] = reader

        messages = _run(client, access_token)

        assert [m["data"] for m in messages if m["type"] == "record"] == ["a", "b"]
        assert _statuses(messages) == ["started", "eof", "stopped"]
        assert reader.reads == 3  # no spinning on None

    def test_stop_releases_a_blocked_reader(self, ws_client, access_token):
        client, built = ws_client

        class OneThenBlock(BlockingReader):
            sent = False

            def read(self):
                if not self.sent:
                    self.sent = True
                    return "first"
                return super().read()

        reader = OneThenBlock()
        built["reader"] = reader

        messages = _run(client, access_token, stop_after=1)

        assert reader.closed.is_set()
        assert _statuses(messages)[-1] == "stopped"

    def test_the_queue_is_capped_and_drops_are_reported(
        self, ws_client, access_token, monkeypatch
    ):
        client, built = ws_client
        monkeypatch.setattr(tc, "_MAX_QUEUED_RECORDS", 5)

        class Burst(ListReader):
            """Hands over its records only once they're all read, so the
            queue overflows before anything is sent."""

            def __init__(self, n):
                super().__init__(range(n))
                self.gate = threading.Event()

            def read(self):
                if not self.records:
                    self.gate.wait(5)
                return super().read()

        reader = Burst(50)
        built["reader"] = reader
        threading.Timer(0.5, reader.gate.set).start()

        messages = _run(client, access_token)

        sent = [m for m in messages if m["type"] == "record"]
        drops = [s for s in _statuses(messages) if s.startswith("dropped ")]
        dropped = sum(int(s.split()[1]) for s in drops)
        assert drops
        assert len(sent) + dropped == 50
        assert _statuses(messages)[-2:] == ["eof", "stopped"]

    def test_a_reader_error_ends_the_run(self, ws_client, access_token):
        client, built = ws_client

        class Fails:
            def read(self):
                raise RuntimeError("device unplugged")

        built["reader"] = Fails()
        messages = _run(client, access_token)
        assert {"type": "error", "message": "device unplugged"} in messages
        assert _statuses(messages)[-1] == "stopped"

    def test_a_refusal_is_sent_as_the_error(self, ws_client, access_token):
        client, built = ws_client
        built["error"] = ValueError("TextFileReader doesn't allow connection tests")
        messages = _run(client, access_token)
        assert messages[0]["type"] == "error"
        assert "TextFileReader doesn't allow connection tests" in messages[0]["message"]

    def test_a_port_error_refuses_and_a_warning_runs(self, ws_client, access_token):
        client, built = ws_client
        built["reader"] = ListReader([])
        built["port_error"] = "Serial port /dev/ttyUSB0 is in use by logger gyr1"
        messages = _run(client, access_token)
        assert messages == [
            {"type": "error", "message": "Serial port /dev/ttyUSB0 is in use by logger gyr1"}
        ]

        built.pop("port_error")
        built["port_warnings"] = ["warning: UDP port 6224 is also read by logger met"]
        messages = _run(client, access_token)
        assert _statuses(messages) == [
            "started",
            "warning: UDP port 6224 is also read by logger met",
            "eof",
            "stopped",
        ]


# ---------------------------------------------------------------------------
# Releasing a reader
# ---------------------------------------------------------------------------


class TestRelease:
    def test_closes_a_serial_port_and_a_socket_nested(self):
        serial_holder = type("SerialLike", (), {})()
        serial_holder.serial = FakeSerial()
        udp_holder = type("UDPLike", (), {})()
        udp_holder.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        composed = type("ComposedLike", (), {})()
        composed.readers = [serial_holder, udp_holder]
        timeout = type("TimeoutLike", (), {})()
        timeout.reader = composed

        tc._release(timeout)

        assert serial_holder.serial.calls == ["cancel_read", "close"]
        assert udp_holder.socket.fileno() == -1

    def test_calls_the_reader_s_own_methods(self):
        calls = []

        class Reader:
            def quit(self):
                calls.append("quit")

            def close(self):
                calls.append("close")

        tc._release(Reader())
        assert calls == ["quit", "close"]

    def test_wakes_a_blocked_recv(self):
        """A UDP socket's recv() in another thread returns once released."""
        holder = type("UDPLike", (), {})()
        holder.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        holder.socket.bind(("127.0.0.1", 0))
        done = threading.Event()

        def receive():
            try:
                holder.socket.recv(1024)
            except OSError:
                pass
            done.set()

        threading.Thread(target=receive, daemon=True).start()
        time.sleep(0.1)
        tc._release(holder)
        assert done.wait(2)


# ---------------------------------------------------------------------------
# Ports a running logger reads
# ---------------------------------------------------------------------------


def test_spec_ports_finds_nested_ports():
    spec = {
        "class": "ComposedReader",
        "kwargs": {
            "readers": [
                {"class": "SerialReader", "kwargs": {"port": "/dev/ttyUSB0"}},
                {
                    "class": "TimeoutReader",
                    "kwargs": {"reader": {"class": "UDPReader", "kwargs": {"port": "6224"}}},
                },
            ]
        },
    }
    assert tc._spec_ports(spec) == ({"/dev/ttyUSB0"}, {6224})


class TestPortProblems:
    @pytest.fixture
    async def running(self):
        """A cruise whose gyr1 reads /dev/ttyUSB0 and met UDP port 6224."""
        from async_fastapi_server_api import AsyncFastAPIServerAPI

        api = AsyncFastAPIServerAPI()
        await api.load_configuration(
            {
                "cruise": {"id": "TEST"},
                "loggers": {
                    "gyr1": {"configs": ["gyr1-off", "gyr1-net"]},
                    "met": {"configs": ["met-off", "met-net"]},
                },
                "modes": {
                    "off": {"gyr1": "gyr1-off", "met": "met-off"},
                    "underway": {"gyr1": "gyr1-net", "met": "met-net"},
                },
                "default_mode": "underway",
                "configs": {
                    "gyr1-off": {"name": "gyr1-off"},
                    "gyr1-net": {
                        "name": "gyr1-net",
                        "readers": [
                            {"class": "SerialReader", "kwargs": {"port": "/dev/ttyUSB0"}}
                        ],
                    },
                    "met-off": {"name": "met-off"},
                    "met-net": {
                        "name": "met-net",
                        "readers": [{"class": "UDPReader", "kwargs": {"port": 6224}}],
                    },
                },
            }
        )
        yield api
        await api.delete_configuration()

    @pytest.mark.asyncio
    async def test_a_logger_s_serial_port_is_refused(self, running):
        error, warnings = await tc._port_problems(
            {"class": "SerialReader", "kwargs": {"port": "/dev/ttyUSB0"}}
        )
        assert "in use by logger gyr1 (gyr1-net)" in error
        assert "switch gyr1 off first (e.g. to gyr1-off)" in error

    @pytest.mark.asyncio
    async def test_a_logger_s_udp_port_is_a_warning(self, running):
        error, warnings = await tc._port_problems(
            {"class": "UDPReader", "kwargs": {"port": 6224}}
        )
        assert error is None
        assert len(warnings) == 1 and "logger met (met-net)" in warnings[0]

    @pytest.mark.asyncio
    async def test_a_switched_off_logger_frees_its_port(self, running):
        await running.set_active_logger_config("gyr1", "gyr1-off")
        assert await tc._port_problems(
            {"class": "SerialReader", "kwargs": {"port": "/dev/ttyUSB0"}}
        ) == (None, [])

    @pytest.mark.asyncio
    async def test_other_ports_are_fine(self, running):
        assert await tc._port_problems(
            {"class": "SerialReader", "kwargs": {"port": "/dev/ttyUSB1"}}
        ) == (None, [])


# ---------------------------------------------------------------------------
# With OpenRVDAS's real readers and rules
# ---------------------------------------------------------------------------


@needs_openrvdas
class TestWithOpenRVDAS:
    @pytest.mark.parametrize(
        "spec, message",
        [
            ({"class": "TextFileReader", "kwargs": {"file_spec": ".env"}},
             "doesn't allow connection tests"),
            ({"class": "LogfileReader", "kwargs": {"filebase": "/var/tmp/x"}},
             "doesn't allow connection tests"),
            ({"class": "PolledSerialReader", "kwargs": {"port": "/dev/null"}},
             "doesn't allow connection tests"),
            ({"class": "Popen", "module": "subprocess"}, "isn't allowed"),
            ({"class": "UDPReader", "kwargs": {"port": 0},
              "mirror_to": {"class": "TextFileWriter"}}, "mirror_to"),
            ({"class": "ComposedReader", "kwargs": {
                "readers": [{"class": "UDPReader", "kwargs": {"port": 0}}],
                "transforms": [{"class": "PrefixTransform", "kwargs": {"prefix": "x"}}]}},
             "transforms"),
            (["not", "a", "reader"], "one reader"),
        ],
    )
    def test_refused(self, spec, message):
        with pytest.raises(ValueError, match=message):
            tc._build_reader(spec)

    def test_nested_readers_are_built(self):
        port = _free_udp_port()
        reader = tc._build_reader(
            {
                "class": "TimeoutReader",
                "kwargs": {
                    "timeout": 5,
                    "reader": {
                        "class": "ComposedReader",
                        "kwargs": {
                            "readers": [{"class": "UDPReader", "kwargs": {"port": port}}]
                        },
                    },
                },
            }
        )
        assert type(reader).__name__ == "TimeoutReader"
        assert type(reader.reader.readers[0]).__name__ == "UDPReader"
        tc._release(reader)

    def test_the_readers_list(self):
        names = {r["class"] for r in tc.testable_readers()}
        assert {"SerialReader", "UDPReader", "ComposedReader", "TimeoutReader"} <= names
        assert not names & {"TextFileReader", "LogfileReader", "PolledSerialReader",
                            "DatabaseReader", "HTTPReader", "NetworkReader"}
        udp = next(r for r in tc.testable_readers() if r["class"] == "UDPReader")
        assert udp["summary"]
        assert {"name": "port", "required": False, "default": None} in udp["parameters"]

    @pytest.mark.asyncio
    async def test_the_readers_endpoint_needs_a_login(self, client, auth_headers):
        resp = await client.get("/api/v1/test-connection/readers")
        assert resp.status_code == 401
        resp = await client.get("/api/v1/test-connection/readers", headers=auth_headers)
        assert resp.status_code == 200
        assert any(r["class"] == "SerialReader" for r in resp.json()["readers"])

    def test_stop_then_start_on_the_same_udp_port(self, access_token, monkeypatch):
        """The real loop with a real UDPReader: after a stop, the port is
        free for the next test."""
        from app.deps import get_async_session
        from app.main import app
        from tests.conftest import _override_get_session

        async def no_port_problems(_spec):
            return None, []

        monkeypatch.setattr(tc, "_port_problems", no_port_problems)
        app.dependency_overrides[get_async_session] = _override_get_session
        client = TestClient(app, raise_server_exceptions=False)

        port = _free_udp_port()
        config = f"class: UDPReader\nkwargs:\n  port: {port}\n"

        def send_until_stopped(stop):
            out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            while not stop.is_set():
                out.sendto(b"hello", ("127.0.0.1", port))
                time.sleep(0.05)
            out.close()

        try:
            for _ in range(2):
                stop = threading.Event()
                threading.Thread(target=send_until_stopped, args=(stop,), daemon=True).start()
                try:
                    messages = _run(client, access_token, stop_after=1, config_yaml=config)
                finally:
                    stop.set()
                assert {"type": "record", "data": "hello"} in messages, messages
                assert _statuses(messages)[-1] == "stopped"
        finally:
            app.dependency_overrides.pop(get_async_session, None)
