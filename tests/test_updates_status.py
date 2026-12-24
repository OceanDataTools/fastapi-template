"""
status:logger_status forwarding and logger_manager freshness (#103).

logger_manager and the cached data server are separate programs. If
logger_manager stops, the CDS keeps answering with empty data and still
holds its last statuses, so the client is told separately whether
logger_manager is reporting (manager_status), and each logger_status carries
its age. A status snapshot is passed on even when it lists no loggers, so the
client can replace what it holds.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api import updates
from app.api.updates import _manager_status

NOW = 1_000_000.0
STALE = updates._MANAGER_STALE_SECONDS


def _status_batch(timestamp, loggers):
    """One CDS data payload holding a status:logger_status record."""
    return {"status:logger_status": [[timestamp, loggers]]}


GYR1_RUNNING = {"gyr1": {"config": "gyr1->on", "status": "RUNNING"}}


class TestManagerStatus:

    def test_nothing_seen(self):
        assert _manager_status(None, NOW) == {"reporting": False, "age": None}

    def test_recent(self):
        assert _manager_status(NOW - 0.5, NOW) == {"reporting": True, "age": 0.5}

    def test_at_the_limit_still_reporting(self):
        assert _manager_status(NOW - STALE, NOW)["reporting"] is True

    def test_too_old(self):
        status = _manager_status(NOW - STALE - 0.1, NOW)
        assert status == {"reporting": False, "age": round(STALE + 0.1, 3)}

    def test_future_timestamp_has_zero_age(self):
        assert _manager_status(NOW + 2, NOW) == {"reporting": True, "age": 0.0}


class _FakeCDS:
    """Answers subscribe with 200 and each ready with the next batch (then
    empty data), and cancels the loop when the client asks for data past
    `rounds`."""

    def __init__(self, batches, rounds):
        self.batches = list(batches)
        self.rounds = rounds
        self.replies = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, raw):
        msg = json.loads(raw)
        if msg["type"] == "subscribe":
            assert msg["fields"] == {"status:logger_status": {"seconds": -1}}
            self.replies.append({"type": "subscribe", "status": 200})
        elif msg["type"] == "ready":
            data = self.batches.pop(0) if self.batches else {}
            self.replies.append({"type": "data", "data": data})

    async def recv(self):
        if not self.replies:
            raise AssertionError("client waited for a reply that never comes")
        reply = self.replies.pop(0)
        if reply["type"] == "data":
            if self.rounds == 0:
                raise asyncio.CancelledError
            self.rounds -= 1
        return json.dumps(reply)


async def _run(cds, times):
    """Run _cds_status_loop against `cds`. time.time() returns the values of
    `times`, one per call (the last one repeated). Returns the messages sent
    to the client, without the cds_connected ones."""
    websocket = MagicMock()
    websocket.send_json = AsyncMock()
    clock = list(times)

    def fake_time():
        return clock.pop(0) if len(clock) > 1 else clock[0]

    with (
        patch.object(updates.websockets, "connect", lambda *a, **k: cds),
        patch.object(updates.time, "time", fake_time),
    ):
        with pytest.raises(asyncio.CancelledError):
            await updates._cds_status_loop(websocket)
    sent = [c.args[0] for c in websocket.send_json.await_args_list]
    return [m for m in sent if m["type"] != "status"]


class TestStatusLoop:

    async def test_fresh_status_forwarded_with_age(self):
        cds = _FakeCDS([_status_batch(NOW - 0.25, GYR1_RUNNING)], rounds=1)
        sent = await _run(cds, [NOW])
        assert sent == [
            {"type": "manager_status", "reporting": True, "age": 0.25},
            {"type": "logger_status", "data": GYR1_RUNNING, "age": 0.25},
        ]

    async def test_manager_status_sent_only_on_change(self):
        batches = [_status_batch(NOW + i, GYR1_RUNNING) for i in range(3)]
        cds = _FakeCDS(batches, rounds=3)
        sent = await _run(cds, [NOW, NOW + 1, NOW + 2])
        assert [m["type"] for m in sent] == [
            "manager_status",
            "logger_status",
            "logger_status",
            "logger_status",
        ]

    async def test_manager_stops(self):
        """The CDS keeps sending empty data after logger_manager stops; once
        its last status is too old, the client is told, once."""
        cds = _FakeCDS([_status_batch(NOW, GYR1_RUNNING)], rounds=4)
        sent = await _run(cds, [NOW, NOW + 1, NOW + STALE + 1, NOW + STALE + 2])
        assert sent == [
            {"type": "manager_status", "reporting": True, "age": 0.0},
            {"type": "logger_status", "data": GYR1_RUNNING, "age": 0.0},
            {"type": "manager_status", "reporting": False, "age": STALE + 1},
        ]

    async def test_manager_comes_back(self):
        batches = [
            _status_batch(NOW, GYR1_RUNNING),
            {},
            _status_batch(NOW + 20, GYR1_RUNNING),
        ]
        cds = _FakeCDS(batches, rounds=3)
        sent = await _run(cds, [NOW, NOW + 10, NOW + 20])
        assert [(m["type"], m.get("reporting")) for m in sent] == [
            ("manager_status", True),
            ("logger_status", None),
            ("manager_status", False),
            ("manager_status", True),
            ("logger_status", None),
        ]

    async def test_old_snapshot_on_subscribe(self):
        """The CDS resends the last status on subscribe even when
        logger_manager stopped long ago: not reporting comes first."""
        old = NOW - 600
        cds = _FakeCDS([_status_batch(old, GYR1_RUNNING)], rounds=1)
        sent = await _run(cds, [NOW])
        assert sent == [
            {"type": "manager_status", "reporting": False, "age": 600.0},
            {"type": "logger_status", "data": GYR1_RUNNING, "age": 600.0},
        ]

    async def test_no_status_yet(self):
        """Nothing in the CDS at all: logger_manager isn't reporting."""
        cds = _FakeCDS([], rounds=2)
        sent = await _run(cds, [NOW])
        assert sent == [{"type": "manager_status", "reporting": False, "age": None}]

    async def test_empty_snapshot_forwarded(self):
        """A cruise with no loggers, or all removed: the client clears them."""
        cds = _FakeCDS([_status_batch(NOW, {})], rounds=1)
        sent = await _run(cds, [NOW])
        assert sent[-1] == {"type": "logger_status", "data": {}, "age": 0.0}

    async def test_malformed_entries_skipped(self):
        loggers = {**GYR1_RUNNING, "bad": "not a dict", "nostatus": {"config": "x"}}
        cds = _FakeCDS([_status_batch(NOW, loggers)], rounds=1)
        sent = await _run(cds, [NOW])
        assert sent[-1]["data"] == {"gyr1": {"status": "RUNNING", "config": "gyr1->on"}}

    async def test_malformed_record_ignored(self):
        cds = _FakeCDS([{"status:logger_status": [["not a time", {}]]}], rounds=1)
        sent = await _run(cds, [NOW])
        assert sent == [{"type": "manager_status", "reporting": False, "age": None}]


class TestCdsUnreachable:

    async def test_manager_not_reporting_when_cds_down(self):
        websocket = MagicMock()
        websocket.send_json = AsyncMock()

        def refuse(*args, **kwargs):
            raise OSError("connection refused")

        async def stop(_delay):
            raise asyncio.CancelledError

        with (
            patch.object(updates.websockets, "connect", refuse),
            patch.object(updates.asyncio, "sleep", stop),
        ):
            with pytest.raises(asyncio.CancelledError):
                await updates._cds_status_loop(websocket)
        sent = [c.args[0] for c in websocket.send_json.await_args_list]
        assert sent == [
            {"type": "status", "cds_connected": False},
            {"type": "manager_status", "reporting": False, "age": None},
        ]
