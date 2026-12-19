"""
status:activity:<logger> records from OpenRVDAS's ActivityWriter (#765) are
forwarded to the client as logger_activity messages: only recent ones, with
their age, and with a periodic resubscribe so that loggers started later are
picked up.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api import updates
from app.api.updates import _logger_activities

NOW = 1_000_000.0


def _record(records=10, since=0.2, deadman=None, stale=False):
    return {
        "records": records,
        "seconds_since_data": since,
        "deadman_seconds": deadman,
        "stale": stale,
    }


class TestLoggerActivities:

    def test_recent_record_passed_on_with_age(self):
        data = {"status:activity:gyr1": [[NOW - 1.25, _record(deadman=10)]]}
        assert _logger_activities(data, NOW) == {
            "gyr1": {**_record(deadman=10), "age": 1.25}
        }

    def test_latest_of_several_records(self):
        data = {
            "status:activity:gyr1": [
                [NOW - 2, _record(records=1)],
                [NOW - 1, _record(records=2)],
            ]
        }
        assert _logger_activities(data, NOW)["gyr1"]["records"] == 2

    def test_old_record_dropped(self):
        """A stopped logger's last record, resent on resubscribe."""
        old = NOW - updates._ACTIVITY_MAX_AGE_SECONDS - 0.1
        data = {
            "status:activity:gone": [[old, _record()]],
            "status:activity:live": [[NOW, _record()]],
        }
        assert set(_logger_activities(data, NOW)) == {"live"}

    def test_future_timestamp_has_zero_age(self):
        data = {"status:activity:gyr1": [[NOW + 3, _record()]]}
        assert _logger_activities(data, NOW)["gyr1"]["age"] == 0.0

    def test_unknown_fields_dropped_and_missing_ones_none(self):
        data = {"status:activity:gyr1": [[NOW, {"records": 3, "pid": 99}]]}
        assert _logger_activities(data, NOW) == {
            "gyr1": {
                "records": 3,
                "seconds_since_data": None,
                "deadman_seconds": None,
                "stale": None,
                "age": 0.0,
            }
        }

    @pytest.mark.parametrize(
        "data",
        [
            {"status:logger_status": [[NOW, _record()]]},
            {"stderr:logger:gyr1": [[NOW, "a message"]]},
            {"status:activity:": [[NOW, _record()]]},
            {"status:activity:gyr1": []},
            {"status:activity:gyr1": "not a list"},
            {"status:activity:gyr1": [[NOW]]},
            {"status:activity:gyr1": [["soon", _record()]]},
            {"status:activity:gyr1": [[NOW, "not a dict"]]},
        ],
    )
    def test_ignored(self, data):
        assert _logger_activities(data, NOW) == {}


class _FakeCDS:
    """A CDS websocket that answers subscribe and ready like the real one:
    subscribe -> {"type": "subscribe", "status": 200}; ready -> a data
    message, preceded by a ready 400 if nothing matched the subscription.
    After `rounds` data messages it raises CancelledError to end the test.
    """

    def __init__(self, batches, rounds, matched=True):
        self.batches = list(batches)
        self.rounds = rounds
        self.matched = matched
        self.sent = []
        self.replies = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg["type"])
        if msg["type"] == "subscribe":
            self.replies.append({"type": "subscribe", "status": 200})
        elif msg["type"] == "ready":
            if not self.matched:
                self.replies.append({"type": "ready", "status": 400})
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


async def _run(cds, clock):
    """Run _cds_activity_loop against `cds`; _clock() returns the
    values of `clock`, one per call (the last one repeated)."""
    websocket = MagicMock()
    websocket.send_json = AsyncMock()
    times = list(clock)

    def fake_time():
        return times.pop(0) if len(times) > 1 else times[0]

    with (
        patch.object(updates.websockets, "connect", lambda *a, **k: cds),
        patch.object(updates.time, "time", lambda: NOW),
        patch.object(updates, "_clock", fake_time),
    ):
        with pytest.raises(asyncio.CancelledError):
            await updates._cds_activity_loop(websocket)
    return [c.args[0] for c in websocket.send_json.await_args_list]


class TestActivityLoop:

    @pytest.mark.asyncio
    async def test_forwards_activity(self):
        batch = {"status:activity:gyr1": [[NOW, _record(records=7)]]}
        cds = _FakeCDS([batch, {}], rounds=2)
        sent = await _run(cds, clock=[0.0])
        assert sent == [
            {
                "type": "logger_activity",
                "data": {"gyr1": {**_record(records=7), "age": 0.0}},
            }
        ]
        assert cds.sent == ["subscribe", "ready", "ready", "ready"]

    @pytest.mark.asyncio
    async def test_resubscribes_periodically(self):
        """A logger that starts after the first subscribe is picked up."""
        interval = updates._ACTIVITY_RESUBSCRIBE_SECONDS
        # _clock() is read at subscribe, then after each data message
        cds = _FakeCDS([{}, {}, {}], rounds=3)
        await _run(cds, clock=[0.0, 1.0, interval, interval + 1.0])
        assert cds.sent == [
            "subscribe",
            "ready",
            "ready",
            "subscribe",
            "ready",
            "ready",
        ]

    @pytest.mark.asyncio
    async def test_answers_only_data_when_nothing_matches(self):
        """The CDS's ready 400 is followed by data; answering both would
        double the requests each round."""
        cds = _FakeCDS([], rounds=3, matched=False)
        sent = await _run(cds, clock=[0.0])
        assert sent == []
        assert cds.sent == ["subscribe", "ready", "ready", "ready", "ready"]
