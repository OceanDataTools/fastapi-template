"""
The stderr log loop (#106): loggers that start after a dashboard connects
are picked up by a periodic resubscribe, and across resubscribes no log
record is lost or sent twice.
"""

import asyncio
import json
import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api import updates
from app.api.updates import _log_history, _new_log_entries


def _line(message, level="WARNING", levelno=30):
    """A stderr record as StdErrLoggingHandler(parse_to_json=True) writes it"""
    return json.dumps({"levelname": level, "levelno": levelno, "message": message})


class TestNewLogEntries:

    def test_sources_and_order(self):
        data = {
            "stderr:logger:gyr1": [[3.0, _line("b")], [1.0, _line("a")]],
            "stderr:logger_manager": [[2.0, _line("m")]],
            "status:logger_status": [[2.5, {}]],
        }
        entries = _new_log_entries(data, {})
        assert [(e["source"], e["message"]) for e in entries] == [
            ("gyr1", "a"),
            ("logger_manager", "m"),
            ("gyr1", "b"),
        ]

    def test_skips_records_already_sent_and_advances_cursor(self):
        cursors = {"stderr:logger:gyr1": 2.0}
        data = {
            "stderr:logger:gyr1": [
                [1.0, _line("old")],
                [2.0, _line("sent")],
                [3.0, _line("new")],
            ]
        }
        entries = _new_log_entries(data, cursors)
        assert [e["message"] for e in entries] == ["new"]
        assert cursors == {"stderr:logger:gyr1": 3.0}
        # The same data again sends nothing
        assert _new_log_entries(data, cursors) == []

    def test_malformed_pairs_ignored(self):
        data = {"stderr:logger:gyr1": [[1.0], "x", ["soon", _line("a")]]}
        assert _new_log_entries(data, {}) == []


class TestLogHistory:

    def test_first_subscribe_sends_recent_history(self):
        assert _log_history(None) == {
            "seconds": 1,
            "back_records": updates._LOG_HISTORY_RECORDS,
        }

    def test_later_subscribe_covers_time_since_the_last(self):
        with patch.object(updates, "_clock", lambda: 112.0):
            assert _log_history(100.0) == {
                "seconds": 12.0 + updates._LOG_RESUBSCRIBE_MARGIN_SECONDS
            }

    def test_lookback_is_capped(self):
        with patch.object(updates, "_clock", lambda: 100_000.0):
            assert _log_history(0.0) == {
                "seconds": updates._LOG_RESUBSCRIBE_MAX_LOOKBACK_SECONDS
            }


class _Clock:
    """One clock for the fake CDS and the loop's _clock()."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _FakeCDS:
    """A CDS websocket with the real server's subscription semantics: a
    wildcard matches only the fields that exist at subscribe time; each
    matched field starts from its records within `seconds` (at least
    `back_records` of them, or just the latest for seconds == -1), and each
    "ready" returns one "data" message with the records newer than the
    field's cursor.

    `script` maps a round number (the count of data messages sent) to a
    function that changes the cache, run before that round's data.
    `advance` is how far the clock moves each round. After `rounds` data
    messages, recv() raises CancelledError to end the test.
    """

    def __init__(self, clock, cache, script, rounds, advance=1.0):
        self.clock = clock
        self.cache = cache  # {field: [(timestamp, value), ...]}
        self.script = script
        self.rounds = rounds
        self.advance = advance
        self.sent_round = 0
        self.cursors = {}
        self.replies = []
        self.subscribes = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _subscribe(self, fields):
        self.subscribes += 1
        self.cursors = {}
        now = self.clock()
        for pattern, spec in fields.items():
            regex = pattern.replace("*", ".+")
            names = (
                [f for f in self.cache if re.search(regex, f)]
                if "*" in pattern
                else [pattern]
            )
            for name in names:
                records = self.cache.get(name, [])
                seconds = spec.get("seconds", 0)
                back = spec.get("back_records", 0)
                if seconds == -1:
                    back = max(back, 1)
                first = len(records)
                if seconds > 0:
                    while first > 0 and now - records[first - 1][0] <= seconds:
                        first -= 1
                first = max(0, min(first, len(records) - back))
                self.cursors[name] = records[first - 1][0] if first > 0 else 0

    async def send(self, raw):
        msg = json.loads(raw)
        if msg["type"] == "subscribe":
            self._subscribe(msg["fields"])
            self.replies.append({"type": "subscribe", "status": 200})
        elif msg["type"] == "ready":
            self.sent_round += 1
            self.clock.now += self.advance
            change = self.script.get(self.sent_round)
            if change:
                change(self)
            data = {}
            for name, cursor in self.cursors.items():
                new = [list(p) for p in self.cache.get(name, []) if p[0] > cursor]
                if new:
                    data[name] = new
                    self.cursors[name] = new[-1][0]
            self.replies.append({"type": "data", "data": data})

    async def recv(self):
        if not self.replies:
            raise AssertionError("client waited for a reply that never comes")
        reply = self.replies.pop(0)
        if reply["type"] == "data" and self.sent_round > self.rounds:
            raise asyncio.CancelledError
        return json.dumps(reply)

    def log(self, field, message):
        self.cache.setdefault(field, []).append((self.clock(), _line(message)))


async def _run(cds, clock):
    websocket = MagicMock()
    websocket.send_json = AsyncMock()
    with (
        patch.object(updates.websockets, "connect", lambda *a, **k: cds),
        patch.object(updates, "_clock", clock),
    ):
        with pytest.raises(asyncio.CancelledError):
            await updates._cds_log_loop(websocket)
    return [
        (e["source"], e["message"])
        for call in websocket.send_json.await_args_list
        for e in call.args[0]["data"]
    ]


class TestLogLoop:

    @pytest.mark.asyncio
    async def test_logger_started_later_is_picked_up_once(self):
        """gyr1 starts logging after the first subscribe. Its records reach
        the client after the next resubscribe, each exactly once, and the
        records of the field that was already there aren't repeated."""
        clock = _Clock()
        cache = {"stderr:logger_manager": [(clock() - 5, _line("history"))]}
        script = {
            2: lambda cds: cds.log("stderr:logger_manager", "m1"),
            3: lambda cds: cds.log("stderr:logger:gyr1", "g1"),
            5: lambda cds: cds.log("stderr:logger:gyr1", "g2"),
            14: lambda cds: cds.log("stderr:logger:gyr1", "g3"),
            15: lambda cds: cds.log("stderr:logger_manager", "m2"),
        }
        cds = _FakeCDS(clock, cache, script, rounds=30)
        sent = await _run(cds, clock)

        assert cds.subscribes >= 3
        assert sent == [
            ("logger_manager", "history"),
            ("logger_manager", "m1"),
            ("gyr1", "g1"),
            ("gyr1", "g2"),
            ("gyr1", "g3"),
            ("logger_manager", "m2"),
        ]

    @pytest.mark.asyncio
    async def test_without_resubscribe_a_new_logger_is_missed(self):
        """The bug: with no resubscribe, gyr1's records never arrive."""
        clock = _Clock()
        script = {3: lambda cds: cds.log("stderr:logger:gyr1", "g1")}
        cds = _FakeCDS(clock, {}, script, rounds=30)
        with patch.object(updates, "_LOG_RESUBSCRIBE_SECONDS", 1e9):
            sent = await _run(cds, clock)
        assert sent == []
