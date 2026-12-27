"""The web UI's Test Connection page: build a reader from a config the user
typed and stream its records back over a WebSocket, and list the readers
that can be tested.

What may be built is decided by OpenRVDAS (logger.listener.listen,
connection_test_allowed; openrvdas #767): readers whose own class declares
TEST_CONNECTION_OK = True, modules only under local., contrib. or logger.,
and no transforms, writers or mirror_to anywhere. The whole config is
checked before anything is built, so a refused reader opens no port. This
is the one place where text from the network becomes running code, since
the web UI never writes cruise definitions.
"""

import asyncio
import inspect
import json
import logging
import queue
import socket
import sys
import threading
from os.path import dirname, realpath
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, WebSocket
from fastapi.websockets import WebSocketState

from app.api.connection import logger_using_port
from app.auth import authenticate_websocket, jwt_required
from app.db.session import AsyncSessionLocal

sys.path.insert(0, dirname(dirname(dirname(dirname(realpath(__file__))))))

try:
    import logger.readers as _openrvdas_readers  # noqa: E402
    from logger.listener.listen import (  # noqa: E402
        component_from_config,
        connection_test_allowed,
    )
    from logger.readers.reader import Reader  # noqa: E402

    _OPENRVDAS_AVAILABLE = True
except ImportError:
    _OPENRVDAS_AVAILABLE = False
    _openrvdas_readers = None  # type: ignore[assignment]
    component_from_config = connection_test_allowed = None  # type: ignore[assignment]
    Reader = None  # type: ignore[assignment,misc]

router = APIRouter(prefix="/api/v1/ws", tags=["Test Connection"])
readers_router = APIRouter(prefix="/api/v1/test-connection", tags=["Test Connection"])

TEST_CONNECTION_ROUTE = "/api/v1/ws/test-connection"

# Records waiting to be sent; past this, records are dropped and counted
_MAX_QUEUED_RECORDS = 1000
# How long a stop waits for the reader's thread to end before reporting
# "stopped" anyway (a read() that ignores close() can block for good)
_STOP_TIMEOUT = 2.0

_END = object()  # reader_loop's last item: the run is over


# ---------------------------------------------------------------------------
# Building the reader
# ---------------------------------------------------------------------------


def _build_reader(spec: Any):
    """The reader a Test Connection config describes, built under
    OpenRVDAS's connection_test_allowed rules. Raises ValueError, with a
    message for the user, if the config isn't allowed or is malformed."""
    if not _OPENRVDAS_AVAILABLE:
        raise ValueError("OpenRVDAS isn't installed on this server")
    if not isinstance(spec, dict):
        raise ValueError("The config must be one reader: a mapping with a 'class' key")
    return component_from_config(spec, allowed=connection_test_allowed)


def _spec_ports(obj: Any) -> tuple[set[str], set[int]]:
    """The serial ports and UDP ports a config's readers name, nested
    readers included."""
    serial_ports: set[str] = set()
    udp_ports: set[int] = set()

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        cls = str(node.get("class") or "")
        kwargs = node.get("kwargs")
        if not isinstance(kwargs, dict):
            kwargs = {}
        port = kwargs.get("port")
        if port is not None:
            if "Serial" in cls:
                serial_ports.add(str(port))
            elif "UDP" in cls:
                try:
                    udp_ports.add(int(port))
                except (TypeError, ValueError):
                    pass
        for value in node.values():
            walk(value)

    walk(obj)
    return serial_ports, udp_ports


async def _port_problems(spec: Any) -> tuple[str | None, list[str]]:
    """(error, warnings) for the ports a config would open, given what the
    running loggers' configs read.

    A serial port a logger reads is refused: two readers on one serial port
    each get only part of its data. A UDP port is only a warning: readers
    can share one (openrvdas #828), but on a unicast port the two readers
    split the datagrams between them.
    """
    serial_ports, udp_ports = _spec_ports(spec)
    if not serial_ports and not udp_ports:
        return None, []
    warnings: list[str] = []
    async with AsyncSessionLocal() as session:
        for port in sorted(serial_ports):
            found = await logger_using_port(session, serial_port=port, udp_port=None)
            if found:
                switch_off = (
                    f" (e.g. to {found['off_config_id']})"
                    if found.get("off_config_id")
                    else ""
                )
                return (
                    f"Serial port {port} is in use by logger {found['logger_id']} "
                    f"({found['active_config_id']}). Two readers on one serial port "
                    f"each get only part of its data: switch {found['logger_id']} "
                    f"off first{switch_off}.",
                    [],
                )
        for udp_port in sorted(udp_ports):
            found = await logger_using_port(
                session, serial_port=None, udp_port=udp_port
            )
            if found:
                warnings.append(
                    f"warning: UDP port {udp_port} is also read by logger "
                    f"{found['logger_id']} ({found['active_config_id']}). On a "
                    f"unicast port the two readers split the records between them."
                )
    return None, warnings


# ---------------------------------------------------------------------------
# Releasing the reader
# ---------------------------------------------------------------------------


def _release(reader: Any, _seen: set[int] | None = None) -> None:
    """Release what a reader holds, so a blocked read() returns and the next
    test can open the same port.

    Readers that hold something release it in close() (TCPReader,
    SocketReader...) or quit()/stop(). SerialReader and UDPReader have only
    BaseModule's close(), which doesn't close their port, so their serial
    port or socket is closed directly. Nested readers (ComposedReader's
    readers, TimeoutReader's reader) are released too.
    """
    seen = _seen if _seen is not None else set()
    if reader is None or id(reader) in seen:
        return
    seen.add(id(reader))

    for name in ("quit", "stop", "close"):
        method = getattr(reader, name, None)
        if callable(method):
            try:
                method()
            except Exception as e:
                logging.debug(
                    "Test connection: %s.%s(): %s", type(reader).__name__, name, e
                )

    attrs = getattr(reader, "__dict__", {})
    serial_port = attrs.get("serial")
    if serial_port is not None:
        for name in ("cancel_read", "close"):
            method = getattr(serial_port, name, None)
            if callable(method):
                try:
                    method()
                except Exception as e:
                    logging.debug("Test connection: serial %s(): %s", name, e)
    sock = attrs.get("socket")
    if isinstance(sock, socket.socket):
        try:
            # Wakes a recv() blocked in the reader's thread
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    for child in [attrs.get("reader"), *(attrs.get("readers") or [])]:
        _release(child, seen)


# ---------------------------------------------------------------------------
# The WebSocket
# ---------------------------------------------------------------------------


@router.websocket("/test-connection")
async def websocket_test_connection(websocket: WebSocket):
    """WebSocket endpoint for live-streaming records from a reader.

    Protocol:
      Client → {"action": "start", "config_yaml": "<yaml string>"}
      Server → {"type": "status",  "message": "started"}
      Server → {"type": "status",  "message": "warning: ..."}  (a shared UDP port)
      Server → {"type": "record",  "data": "<string>"}
      Server → {"type": "status",  "message": "dropped N records"}
      Server → {"type": "status",  "message": "eof"}     (the reader has no more data)
      Server → {"type": "error",   "message": "<string>"}
      Client → {"action": "stop"}
      Server → {"type": "status",  "message": "stopped"}  (always last)
    """
    # JWT only: this endpoint runs reader code on the server, so it is not
    # offered to API keys.
    if await authenticate_websocket(websocket, TEST_CONNECTION_ROUTE) is None:
        return

    await websocket.accept()

    stop_event = threading.Event()
    record_queue: queue.Queue = queue.Queue(maxsize=_MAX_QUEUED_RECORDS)
    dropped = [0]
    dropped_lock = threading.Lock()
    reader = None
    reader_thread: threading.Thread | None = None

    def put_status(item: Any) -> None:
        """Queue a status, error or the end marker; these are never dropped
        (the reader thread stops right after them)."""
        while not stop_event.is_set():
            try:
                record_queue.put(item, timeout=0.1)
                return
            except queue.Full:
                continue

    def reader_loop(reader):
        try:
            while not stop_event.is_set():
                record = reader.read()
                if stop_event.is_set():
                    break
                if record is None:
                    # The end of the reader's data, as it is for the Listener
                    put_status({"type": "status", "message": "eof"})
                    break
                try:
                    record_queue.put_nowait({"type": "record", "data": str(record)})
                except queue.Full:
                    with dropped_lock:
                        dropped[0] += 1
        except Exception as e:
            if not stop_event.is_set():
                put_status({"type": "error", "message": str(e)})
        finally:
            put_status(_END)

    try:
        # Wait for a start command
        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=60.0)
        except asyncio.TimeoutError:
            if websocket.client_state == WebSocketState.CONNECTED:
                await websocket.send_json(
                    {"type": "error", "message": "Timed out waiting for start command"}
                )
            return

        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            await websocket.send_json({"type": "error", "message": "Invalid JSON"})
            return

        if msg.get("action") != "start":
            await websocket.send_json(
                {"type": "error", "message": "Expected action 'start'"}
            )
            return

        config_yaml = msg.get("config_yaml", "")
        try:
            config = yaml.safe_load(config_yaml)
            error, warnings = await _port_problems(config)
            if error:
                await websocket.send_json({"type": "error", "message": error})
                return
            reader = _build_reader(config)
        except Exception as e:
            await websocket.send_json(
                {"type": "error", "message": f"Failed to create reader: {e}"}
            )
            return

        await websocket.send_json({"type": "status", "message": "started"})
        for warning in warnings:
            await websocket.send_json({"type": "status", "message": warning})

        reader_thread = threading.Thread(
            target=reader_loop, args=(reader,), daemon=True
        )
        reader_thread.start()

        # Pump records to the client while listening for stop
        ended = False
        while websocket.client_state == WebSocketState.CONNECTED and not ended:
            # Drain any queued records
            while True:
                try:
                    item = record_queue.get_nowait()
                except queue.Empty:
                    break
                if item is _END:
                    ended = True
                    break
                await websocket.send_json(item)

            with dropped_lock:
                count, dropped[0] = dropped[0], 0
            if count:
                await websocket.send_json(
                    {"type": "status", "message": f"dropped {count} records"}
                )
            if ended:
                break

            # Check for an incoming stop message (non-blocking)
            try:
                raw2 = await asyncio.wait_for(websocket.receive_text(), timeout=0.1)
                msg2 = json.loads(raw2)
                if msg2.get("action") == "stop":
                    break
            except (asyncio.TimeoutError, json.JSONDecodeError):
                pass
            except Exception:
                break

    finally:
        stop_event.set()
        if reader is not None:
            await asyncio.to_thread(_release, reader)
        if reader_thread is not None:
            await asyncio.to_thread(reader_thread.join, _STOP_TIMEOUT)
            if reader_thread.is_alive():
                logging.warning(
                    "Test connection: %s's read() didn't return after it was "
                    "released; its port may stay open until it does",
                    type(reader).__name__,
                )
        if websocket.client_state == WebSocketState.CONNECTED:
            try:
                await websocket.send_json({"type": "status", "message": "stopped"})
                await websocket.close()
            except Exception:
                pass
        logging.debug("test-connection WebSocket closed")


# ---------------------------------------------------------------------------
# The readers that can be tested
# ---------------------------------------------------------------------------


def _json_default(value: Any) -> Any:
    """A parameter default as JSON can carry it: as is if it's plain data,
    otherwise its repr."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_default(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_default(v) for k, v in value.items()}
    return repr(value)


def _reader_info(cls: type) -> dict[str, Any]:
    """A reader class as GET /test-connection/readers lists it."""
    doc = inspect.getdoc(cls) or inspect.getdoc(getattr(cls, "__init__", None)) or ""
    summary = next((line.strip() for line in doc.splitlines() if line.strip()), "")
    parameters = []
    try:
        # The constructor's parameters, without self
        signature = inspect.signature(cls)
    except (TypeError, ValueError):
        signature = None
    if signature is not None:
        for name, param in signature.parameters.items():
            if param.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                continue
            required = param.default is inspect.Parameter.empty
            parameters.append(
                {
                    "name": name,
                    "required": required,
                    "default": None if required else _json_default(param.default),
                }
            )
    return {
        "class": cls.__name__,
        "module": cls.__module__,
        "summary": summary,
        "parameters": parameters,
    }


def testable_readers() -> list[dict[str, Any]]:
    """The logger.readers classes that allow connection tests: those whose
    own class declares TEST_CONNECTION_OK = True (not inherited, as
    connection_test_allowed checks). local/ and contrib/ aren't scanned,
    since importing them runs their code; their readers can still be
    tested by naming their module."""
    if not _OPENRVDAS_AVAILABLE:
        return []
    found = []
    for name in sorted(dir(_openrvdas_readers)):
        cls = getattr(_openrvdas_readers, name)
        if (
            inspect.isclass(cls)
            and issubclass(cls, Reader)
            and cls.__dict__.get("TEST_CONNECTION_OK") is True
        ):
            found.append(_reader_info(cls))
    return found


@readers_router.get("/readers", dependencies=[Depends(jwt_required())])
async def list_testable_readers() -> dict[str, Any]:
    """The readers Test Connection can build, with their constructor
    parameters, for the page's reader picker."""
    if not _OPENRVDAS_AVAILABLE:
        raise HTTPException(
            status_code=503, detail="OpenRVDAS isn't installed on this server"
        )
    return {"readers": testable_readers()}
