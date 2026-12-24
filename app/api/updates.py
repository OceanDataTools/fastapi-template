import asyncio
import json
import logging
import re
import time

import websockets
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select

from app.config import settings
from app.db.session import AsyncSessionLocal
from app.models_openrvdas import LastUpdate

# "2026-05-05 12:34:56,789Z 20 INFO logger_manager.py:360 some message"
_LOG_RE = re.compile(r"^(\S+Z)\s+(\d+)\s+(\w+)\s+(\S+)\s+(.*)$", re.DOTALL)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Updates"])

_READY = json.dumps({"type": "ready"})
# If no CDS data arrives for this long, reconnect and re-subscribe so a
# quiet CDS (e.g. logger_manager briefly offline) never blocks forever.
# Chosen to be comfortably longer than the websockets default ping interval
# (20 s) so routine keepalive pings don't trigger a reconnect.
_CDS_RECV_TIMEOUT = 60.0

# logger_manager writes status:logger_status every 0.5 s (its --interval).
# If the latest one is older than this, logger_manager counts as not
# reporting: it has stopped, or can't reach the CDS, and the last statuses
# may no longer be true (#103).
_MANAGER_STALE_SECONDS = 5.0

# Each logger's ActivityWriter (OpenRVDAS #765) publishes
# status:activity:<logger> about once a second.
_ACTIVITY_PREFIX = "status:activity:"
# The CDS expands a wildcard against the fields it has at subscribe time, so
# subscribe again this often to pick up loggers that have started since.
_ACTIVITY_RESUBSCRIBE_SECONDS = 10.0
# Activity records older than this aren't passed on: the CDS keeps a stopped
# logger's last record, and sends it again on each subscribe.
_ACTIVITY_MAX_AGE_SECONDS = 5.0
# The fields of an activity record passed on to the client
_ACTIVITY_RECORD_FIELDS = ("records", "seconds_since_data", "deadman_seconds", "stale")


def _clock() -> float:
    """Seconds on a monotonic clock, for the resubscribe interval."""
    return time.monotonic()


def _cds_url() -> str:
    return f"ws://{settings.cached_data_server_host}:{settings.cached_data_server_port}"


async def _db_poll_loop(websocket: WebSocket) -> None:
    """Poll LastUpdate table; push change events to the client."""
    # Sentinel distinct from None: on a fresh install there is no LastUpdate
    # row, so ts is None on every poll. Using None as the "first pass" marker
    # made that look like a change each time and sent "update" every 0.5 s.
    unset = object()
    last_ts: object = unset

    while True:
        try:
            async with AsyncSessionLocal() as session:
                result = await session.execute(
                    select(LastUpdate).order_by(LastUpdate.timestamp.desc()).limit(1)
                )
                latest = result.scalar_one_or_none()
                ts = latest.timestamp if latest else None
        except Exception as e:
            logger.debug("DB poll loop: %s: %s", type(e).__name__, e)
            await asyncio.sleep(0.5)
            continue

        if last_ts is unset or ts != last_ts:
            last_ts = ts
            try:
                await websocket.send_json({"type": "update"})
            except Exception:
                return  # Client disconnected

        await asyncio.sleep(0.5)


def _logger_status(info: dict) -> dict:
    """The part of one logger's status:logger_status entry sent to the
    client: its status and its config (None if missing). Data activity comes
    from the ActivityWriter's status:activity:<logger> records instead."""
    return {"status": info["status"], "config": info.get("config")}


def _manager_status(last_status_time: float | None, now: float) -> dict:
    """The client's manager_status payload: whether logger_manager is
    reporting, given the CDS timestamp of its latest status:logger_status
    (None if none has been seen), and that status's age in seconds."""
    if last_status_time is None:
        return {"reporting": False, "age": None}
    age = max(0.0, now - last_status_time)
    return {"reporting": age <= _MANAGER_STALE_SECONDS, "age": round(age, 3)}


async def _cds_status_loop(websocket: WebSocket) -> None:
    """Subscribe to status:logger_status in the CDS and forward to the client.

    Each status:logger_status record is a full snapshot of every logger, and
    is sent as {"type": "logger_status", "data": {...}, "age": seconds} even
    when it lists no loggers, so the client can replace what it holds.

    Also reports whether logger_manager is reporting: {"type":
    "manager_status", "reporting": bool, "age": seconds or None}, sent before
    the first status and whenever "reporting" changes. logger_manager and the
    CDS are separate programs, so if logger_manager stops, the CDS keeps
    answering with empty data and its last statuses look current (#103).
    Checked on every CDS data message, which arrive about once a second even
    when empty.

    Also owns CDS connectivity reporting: sends {"type": "status",
    "cds_connected": bool} whenever the connection state changes, so
    _db_poll_loop no longer needs to probe CDS independently.

    Retries on CDS failures with exponential backoff.  Reconnects after a
    recv timeout so a quiet CDS (e.g. logger_manager briefly offline) never
    causes the subscription to block indefinitely.  Exits immediately when
    the client WebSocket is no longer writable.
    """
    retry_delay = 1.0
    last_cds: bool | None = None
    # CDS timestamp of the latest status:logger_status seen, and the
    # "reporting" value last sent to the client (None: nothing sent yet)
    last_status_time: float | None = None
    last_reporting: bool | None = None

    async def _notify_manager(status: dict) -> None:
        """Send manager_status if "reporting" changed. Raises if the client
        has gone."""
        nonlocal last_reporting
        if status["reporting"] != last_reporting:
            last_reporting = status["reporting"]
            await websocket.send_json({"type": "manager_status", **status})

    async def _notify(connected: bool) -> None:
        nonlocal last_cds
        if connected != last_cds:
            last_cds = connected
            try:
                await websocket.send_json(
                    {"type": "status", "cds_connected": connected}
                )
            except Exception:
                pass

    while True:
        try:
            async with websockets.connect(_cds_url(), max_size=None) as cds_ws:
                retry_delay = 1.0
                await _notify(True)
                await cds_ws.send(
                    json.dumps(
                        {
                            "type": "subscribe",
                            "fields": {"status:logger_status": {"seconds": -1}},
                        }
                    )
                )

                while True:
                    try:
                        raw = await asyncio.wait_for(
                            cds_ws.recv(), timeout=_CDS_RECV_TIMEOUT
                        )
                    except asyncio.TimeoutError:
                        break  # Exit inner loop → outer loop reconnects immediately

                    msg = json.loads(raw if isinstance(raw, str) else raw.decode())

                    if msg.get("type") == "subscribe" and msg.get("status") == 200:
                        await cds_ws.send(_READY)

                    elif msg.get("type") == "data":
                        pairs = (msg.get("data") or {}).get("status:logger_status")
                        latest = pairs[-1] if pairs else None
                        statuses = None
                        if (
                            isinstance(latest, (list, tuple))
                            and len(latest) >= 2
                            and isinstance(latest[0], (int, float))
                            and isinstance(latest[1], dict)
                        ):
                            last_status_time = float(latest[0])
                            statuses = {
                                lid: _logger_status(info)
                                for lid, info in latest[1].items()
                                if isinstance(info, dict) and "status" in info
                            }
                        manager = _manager_status(last_status_time, time.time())
                        try:
                            # Before the statuses, so the client never shows
                            # an old snapshot as current
                            await _notify_manager(manager)
                            if statuses is not None:
                                await websocket.send_json(
                                    {
                                        "type": "logger_status",
                                        "data": statuses,
                                        "age": manager["age"],
                                    }
                                )
                        except Exception:
                            return  # Client disconnected
                        await cds_ws.send(_READY)

        except Exception as e:
            await _notify(False)
            # Without the CDS, logger_manager can't be heard either
            try:
                await _notify_manager(_manager_status(None, time.time()))
            except Exception:
                return  # Client disconnected
            logger.debug(
                "CDS status loop: %s: %s, retrying in %.1fs",
                type(e).__name__,
                e,
                retry_delay,
            )
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 30.0)


def _logger_activities(data: dict, now: float) -> dict:
    """The client's logger_activity payload from one CDS data message: for
    each status:activity:<logger> field, its latest record if that is no
    more than _ACTIVITY_MAX_AGE_SECONDS old, plus that age in seconds."""
    activities = {}
    for field_name, pairs in data.items():
        if not field_name.startswith(_ACTIVITY_PREFIX) or not isinstance(pairs, list):
            continue
        logger_id = field_name.removeprefix(_ACTIVITY_PREFIX)
        if not logger_id or not pairs:
            continue
        pair = pairs[-1]
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            continue
        timestamp, value = pair[0], pair[1]
        if not isinstance(timestamp, (int, float)) or not isinstance(value, dict):
            continue
        age = max(0.0, now - timestamp)
        if age > _ACTIVITY_MAX_AGE_SECONDS:
            continue
        activity = {field: value.get(field) for field in _ACTIVITY_RECORD_FIELDS}
        activity["age"] = round(age, 3)
        activities[logger_id] = activity
    return activities


async def _cds_activity_loop(websocket: WebSocket) -> None:
    """Subscribe to status:activity:* in the CDS and forward each logger's
    latest activity record to the client as {"type": "logger_activity",
    "data": {<logger>: {records, seconds_since_data, deadman_seconds, stale,
    age}}}.

    Subscribes again every _ACTIVITY_RESUBSCRIBE_SECONDS, so that loggers
    started after the first subscribe are included. Doing so resends the
    latest record of every field, including those of loggers that have since
    stopped; _logger_activities() drops records that old. The client should
    likewise treat a logger whose activity stops arriving as having none.

    CDS connectivity is reported by _cds_status_loop, not here.
    """
    retry_delay = 1.0
    subscribe = json.dumps(
        {"type": "subscribe", "fields": {f"{_ACTIVITY_PREFIX}*": {"seconds": -1}}}
    )
    while True:
        try:
            async with websockets.connect(_cds_url(), max_size=None) as cds_ws:
                retry_delay = 1.0
                await cds_ws.send(subscribe)
                subscribed_at = _clock()

                while True:
                    try:
                        raw = await asyncio.wait_for(
                            cds_ws.recv(), timeout=_CDS_RECV_TIMEOUT
                        )
                    except asyncio.TimeoutError:
                        break  # Reconnect

                    msg = json.loads(raw if isinstance(raw, str) else raw.decode())
                    msg_type = msg.get("type")

                    if msg_type == "subscribe" and msg.get("status") == 200:
                        await cds_ws.send(_READY)
                        continue
                    # The CDS answers each "ready" with one "data" message,
                    # empty if nothing is new, after a "ready" status 400 if
                    # no field matched; answer only the "data".
                    if msg_type != "data":
                        continue

                    activities = _logger_activities(msg.get("data") or {}, time.time())
                    if activities:
                        try:
                            await websocket.send_json(
                                {"type": "logger_activity", "data": activities}
                            )
                        except Exception:
                            return  # Client disconnected

                    if _clock() - subscribed_at >= _ACTIVITY_RESUBSCRIBE_SECONDS:
                        await cds_ws.send(subscribe)
                        subscribed_at = _clock()
                    else:
                        await cds_ws.send(_READY)

        except Exception as e:
            logger.debug(
                "CDS activity loop: %s: %s, retrying in %.1fs",
                type(e).__name__,
                e,
                retry_delay,
            )
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 30.0)


def _parse_log_entry(source: str, cds_ts: float, value: object) -> dict | None:
    """Parse a CDS log value into a structured log entry dict."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None

    # JSON format produced by StdErrLoggingHandler(parse_to_json=True)
    try:
        parsed = json.loads(value)
        if isinstance(parsed, dict) and "message" in parsed:
            return {
                "source": source,
                "timestamp": cds_ts,
                "levelname": parsed.get("levelname", "INFO"),
                "levelno": int(parsed.get("levelno", 20)),
                "message": parsed.get("message", ""),
            }
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    # Raw format: "<datetime>Z <levelno> <levelname> <file>:<line> <message>"
    m = _LOG_RE.match(value)
    if m:
        _asctime, levelno_str, levelname, location, message = m.groups()
        try:
            levelno = int(levelno_str)
        except ValueError:
            levelno = 20
        return {
            "source": source,
            "timestamp": cds_ts,
            "levelname": levelname,
            "levelno": levelno,
            "message": f"{location} {message}",
        }

    return {
        "source": source,
        "timestamp": cds_ts,
        "levelname": "INFO",
        "levelno": 20,
        "message": value,
    }


_LOG_HISTORY_RECORDS = 100  # Records per logger to fetch on first connect
# The CDS expands a wildcard against the fields it has at subscribe time, so
# subscribe again this often to pick up loggers that have started since (#106).
_LOG_RESUBSCRIBE_SECONDS = 10.0
# Each resubscribe looks back over the time since the previous one, plus this
# much, so a field created in between has all its records covered.
_LOG_RESUBSCRIBE_MARGIN_SECONDS = 5.0
# ...but no further than this, e.g. after a long CDS outage
_LOG_RESUBSCRIBE_MAX_LOOKBACK_SECONDS = 300.0


def _log_history(subscribed_at: float | None) -> dict:
    """The lookback for a stderr subscribe: on the first one (subscribed_at
    None), the last _LOG_HISTORY_RECORDS records of each field, so a page
    refresh gets recent history; after that, everything since the previous
    subscribe began (_clock() time), plus a margin."""
    if subscribed_at is None:
        # seconds=1 is required: seconds=0 makes the CDS skip the
        # back_records logic. With seconds=1 every existing record is
        # "older than 1 second", so the CDS returns exactly back_records of
        # each field.
        return {"seconds": 1, "back_records": _LOG_HISTORY_RECORDS}
    lookback = _clock() - subscribed_at + _LOG_RESUBSCRIBE_MARGIN_SECONDS
    return {"seconds": min(lookback, _LOG_RESUBSCRIBE_MAX_LOOKBACK_SECONDS)}


def _new_log_entries(data: dict, cursors: dict[str, float]) -> list:
    """Log entries from one CDS data message, oldest first, skipping records
    already sent: those no newer than the field's cursor, the CDS timestamp
    of the last record sent from it. Advances the cursors."""
    entries = []
    for field_name, pairs in data.items():
        if not field_name.startswith("stderr:") or not isinstance(pairs, list):
            continue
        if field_name == "stderr:logger_manager":
            source = "logger_manager"
        elif field_name.startswith("stderr:logger:"):
            source = field_name.removeprefix("stderr:logger:")
        else:
            continue

        valid = [
            pair
            for pair in pairs
            if isinstance(pair, (list, tuple))
            and len(pair) >= 2
            and isinstance(pair[0], (int, float))
        ]
        cursor = cursors.get(field_name)
        for pair in sorted(valid, key=lambda p: p[0]):
            timestamp = pair[0]
            if cursor is not None and timestamp <= cursor:
                continue  # already sent, before a resubscribe
            cursor = timestamp
            entry = _parse_log_entry(source, timestamp, pair[1])
            if entry:
                entries.append(entry)
        if cursor is not None:
            cursors[field_name] = cursor

    entries.sort(key=lambda e: e["timestamp"])
    return entries


async def _cds_log_loop(websocket: WebSocket) -> None:
    """Subscribe to stderr fields in the CDS and forward log entries to the client.

    Uses CDS wildcard subscriptions (stderr:logger:*) so every logger field is
    covered regardless of whether its name matches the DB. The CDS expands a
    wildcard only when it gets a subscribe, so this subscribes again every
    _LOG_RESUBSCRIBE_SECONDS, and after a reconnect, to pick up loggers that
    have started since.

    The first subscribe sends recent history (restoring the log panel and
    warning indicators after a page refresh). Each later one looks back over
    the time since the one before, so nothing a new logger logged in between
    is lost, and a cursor per field drops the records already sent, so
    nothing is sent twice.
    """
    retry_delay = 1.0
    cursors: dict[str, float] = {}
    # _clock() time of the latest subscribe, or None before the first
    subscribed_at: float | None = None
    fields_pattern = ("stderr:logger_manager", "stderr:logger:*")

    async def _subscribe(cds_ws) -> None:
        nonlocal subscribed_at
        history = _log_history(subscribed_at)
        subscribed_at = _clock()
        fields = {name: history for name in fields_pattern}
        await cds_ws.send(json.dumps({"type": "subscribe", "fields": fields}))

    while True:
        try:
            async with websockets.connect(_cds_url(), max_size=None) as cds_ws:
                retry_delay = 1.0
                await _subscribe(cds_ws)

                while True:
                    try:
                        raw = await asyncio.wait_for(
                            cds_ws.recv(), timeout=_CDS_RECV_TIMEOUT
                        )
                    except asyncio.TimeoutError:
                        break  # Reconnect

                    msg = json.loads(raw if isinstance(raw, str) else raw.decode())

                    if msg.get("type") == "subscribe" and msg.get("status") == 200:
                        await cds_ws.send(_READY)
                        continue
                    # The CDS answers each "ready" with one "data" message,
                    # after a "ready" status 400 if no field matched; answer
                    # only the "data".
                    if msg.get("type") != "data":
                        continue

                    entries = _new_log_entries(msg.get("data") or {}, cursors)
                    if entries:
                        try:
                            await websocket.send_json(
                                {
                                    "type": "log_entries",
                                    "data": entries,
                                }
                            )
                        except Exception:
                            return  # Client disconnected

                    assert subscribed_at is not None
                    if _clock() - subscribed_at >= _LOG_RESUBSCRIBE_SECONDS:
                        await _subscribe(cds_ws)
                    else:
                        await cds_ws.send(_READY)

        except Exception as e:
            logger.debug(
                "CDS log loop: %s: %s, retrying in %.1fs",
                type(e).__name__,
                e,
                retry_delay,
            )
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 30.0)


@router.websocket("/api/v1/updates/ws")
async def logger_state_updates(websocket: WebSocket):
    """Push state-change notifications, CDS health, live logger status, data
    activity, and log entries."""
    await websocket.accept()

    db_task = asyncio.create_task(_db_poll_loop(websocket))
    cds_task = asyncio.create_task(_cds_status_loop(websocket))
    log_task = asyncio.create_task(_cds_log_loop(websocket))
    activity_task = asyncio.create_task(_cds_activity_loop(websocket))
    tasks = [db_task, cds_task, log_task, activity_task]

    try:
        await asyncio.wait(
            tasks,
            return_when=asyncio.FIRST_COMPLETED,
        )
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await websocket.close()
        except Exception:
            pass
