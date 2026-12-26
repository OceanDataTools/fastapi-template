#!/usr/bin/env python3
"""
API for interacting with the OpenRVDAS data store using updated CRUDs.
"""

import logging
import sys
import json
from typing import Any, Dict, List, Optional
from os.path import dirname, realpath
from datetime import date, datetime, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

sys.path.append(dirname(dirname(realpath(__file__))))
try:
    from logger.utils.timestamp import DATE_FORMAT  # noqa: E402
except ImportError:
    DATE_FORMAT = "%Y-%m-%d"  # type: ignore[assignment]  # as in logger.utils.timestamp
try:
    # Each config belongs to exactly one logger (OpenRVDAS #758)
    from logger.utils.read_config import check_one_logger_per_config  # noqa: E402
except ImportError:  # OpenRVDAS before #834, or no OpenRVDAS at all
    check_one_logger_per_config = None  # type: ignore[assignment]

sys.path.append(dirname(realpath(__file__)))
from app.db.session import AsyncSessionLocal
from app.db.locks import sqlite_write_lock
from app.db import (
    config_crud as crud_configs,
    cruise_crud as crud_cruise,
    log_message_crud as crud_log_messages,
    logger_config_state_crud as crud_logger_config_state,
    logger_crud as crud_loggers,
    mode_crud as crud_modes,
)
from app.db.last_update import bump_revision
from app.models_openrvdas import LoggerConfigState


################################################################################
def _cruise_date(name: str, value: Any) -> Optional[datetime]:
    """A cruise definition's start or end as a UTC datetime, or None if it
    has none. YAML gives an unquoted date (start: 2026-01-05) as a date, a
    quoted one as a string; both are accepted, as is a datetime or an ISO
    8601 date and time. Anything else raises ValueError, which the load
    endpoint returns as a 400."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        try:
            return datetime.strptime(text, DATE_FORMAT).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            pass
        else:
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    raise ValueError(
        f"Cruise {name} {value!r} isn't a date; use YYYY-MM-DD, e.g. 2026-01-05")


def _format_date(value: Optional[datetime]) -> Optional[str]:
    """A stored cruise date as get_configuration() returns it, or None."""
    return datetime.strftime(value, DATE_FORMAT) if value else None


################################################################################
def _epoch(dt: datetime) -> float:
    """Seconds since the epoch of a stored timestamp. SQLite gives back
    naive datetimes; they're UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _since_datetime(since_timestamp: Any) -> datetime:
    """A ServerAPI since_timestamp (seconds since the epoch, or a datetime)
    as a UTC datetime, for a coarse database filter."""
    if isinstance(since_timestamp, datetime):
        if since_timestamp.tzinfo is None:
            return since_timestamp.replace(tzinfo=timezone.utc)
        return since_timestamp
    return datetime.fromtimestamp(float(since_timestamp), tz=timezone.utc)


################################################################################
class AsyncFastAPIServerAPI:
    """API for interacting with OpenRVDAS data store."""

    ############################################################################
    # ------------------- Internal session helpers ----------------------------#
    ############################################################################

    async def _with_session(self, func, *args, **kwargs):
        """Helper to manage a single session for a function."""
        async with AsyncSessionLocal() as session:
            return await func(session, *args, **kwargs)

    async def _with_transaction(self, func, *args, **kwargs):
        """Helper to manage a single session and wrap writes in a transaction."""
        async with sqlite_write_lock:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    result = await func(session, *args, **kwargs)
                return result

    ############################################################################
    # -------------------------- Update helpers --------------------------------
    ############################################################################

    async def _touch_last_update(self, session):
        """Tell other processes' caches and the updates WebSocket that the
        data changed (app/db/last_update.py)."""
        await bump_revision(session)

    ############################################################################
    # -------------------------- Read Methods ---------------------------------
    ############################################################################

    async def get_configuration(self):
        async def _inner(session):
            cruise = await crud_cruise.get_cruise(session)
            if not cruise:
                # No cruise definition loaded yet. Return None, as the Django
                # and SQLite ServerAPIs do, so LoggerManager can tell this
                # apart from a loaded cruise and wait quietly.
                return None
            active_mode = await crud_modes.get_active_mode(session, hydrate_configs=True)
            default_mode = await crud_modes.get_default_mode(session, hydrate_configs=True)
            modes = await crud_modes.list_modes(session, hydrate_configs=True)
            loggers = await crud_loggers.list_loggers(session, hydrate_configs=True)

            return {
                "id": cruise["id"] if cruise else None,
                "start": _format_date(cruise["start"]),
                "end": _format_date(cruise["end"]),
                "config_filename": cruise.get("config_filename") if cruise else None,
                "loaded_time": cruise.get("loaded_time") if cruise else None,
                "active_mode": active_mode["id"] if active_mode else None,
                "default_mode": default_mode["id"] if default_mode else None,
                "modes": modes,
                "loggers": loggers,
            }

        return await self._with_session(_inner)

    async def get_modes(self):
        """The names of the cruise's modes, as ServerAPI.get_modes() returns
        them, e.g. ["off", "port", "underway"]."""
        async def _inner(session):
            modes = await crud_modes.list_modes(session, hydrate_configs=False)
            return [mode["id"] for mode in modes]
        return await self._with_session(_inner)

    async def get_active_mode(self, hydrate_configs: bool = True):
        async def _inner(session):
            mode = await crud_modes.get_active_mode(session, hydrate_configs=hydrate_configs)
            return mode.get("id") if mode else None
        return await self._with_session(_inner)

    async def get_default_mode(self, hydrate_configs: bool = True):
        async def _inner(session):
            mode = await crud_modes.get_default_mode(session, hydrate_configs=hydrate_configs)
            return mode.get("id") if mode else None
        return await self._with_session(_inner)

    async def get_loggers(self):
        async def _inner(session):
            loggers = await crud_loggers.list_loggers(session, hydrate_configs=True)
            return {
                logger.get("id"): {
                    "configs": {cfg.get("id"): cfg for cfg in logger.get("configs", [])},
                }
                for logger in loggers if logger.get("id")
            }
        return await self._with_session(_inner)

    async def get_logger(self, logger_id: str):
        async def _inner(session):
            logger = await crud_loggers.get_logger(session, logger_id, hydrate_configs=True)
            if not logger:
                raise KeyError(f"Logger {logger_id} not found")
            return {
                "configs": {cfg.get("id"): cfg for cfg in logger.get("configs", [])},
            }
        return await self._with_session(_inner)

    async def get_logger_config(self, config_id: str):
        """The named config as a dict ({"readers": ..., "writers": ...}),
        as ServerAPI.get_logger_config() returns it."""
        async def _inner(session):
            try:
                cfg = await crud_configs.get_config(session, config_id)
            except NoResultFound:
                cfg = None
            if not cfg:
                raise KeyError(f"Config {config_id} not found")
            return json.loads(cfg.get("config_json") or "{}")
        return await self._with_session(_inner)

    async def get_logger_configs(self, mode_id: Optional[str] = None):
        async def _inner(session):
            if mode_id is None:
                # Return the currently desired config per logger from LoggerConfigState,
                # which is what set_active_logger_config and set_active_mode write to.
                latest_states = await crud_logger_config_state.get_latest_status_per_logger(session)
                if not latest_states:
                    return None
                result = {}
                for logger_id, state in latest_states.items():
                    config_id = state.get("config_id")
                    if config_id:
                        cfg = await crud_configs.get_config(session, config_id)
                        if cfg:
                            config_dict = json.loads(cfg.get("config_json") or "{}")
                            config_dict["name"] = config_id
                            result[logger_id] = config_dict
                return result if result else None
            else:
                mode = await crud_modes.get_mode(session, mode_id, hydrate_configs=True)
                if not mode:
                    raise KeyError(f"Mode {mode_id} not found")
                return {
                    cfg.get("logger_id"): {
                        "name": cfg.get("id"),
                        "config_json": cfg.get("config_json"),
                        "logger": cfg.get("logger")
                    }
                    for cfg in mode.get("configs", [])
                }
        return await self._with_session(_inner)

    async def get_logger_config_name(self, logger_id: str, mode_id: Optional[str] = None):
        async def _inner(session):
            if mode_id is None:
                mode = await crud_modes.get_active_mode(session, hydrate_configs=True)
            else:
                mode = await crud_modes.get_mode(session, mode_id, hydrate_configs=True)
            if not mode:
                raise KeyError("No active mode - is a cruise definition loaded?")
            logger = await crud_loggers.get_logger(session, logger_id, hydrate_configs=True)
            if not logger:
                raise KeyError(f"Logger {logger_id} not found")
            for cfg in mode.get("configs", []):
                if cfg.get("logger_id") == logger.get("id"):
                    return cfg.get("id")
            raise KeyError(f"No Config for logger {logger_id} in mode {mode.get('id')}")
        return await self._with_session(_inner)

    async def get_logger_config_names(self, logger_id: str):
        async def _inner(session):
            logger = await crud_loggers.get_logger(session, logger_id, hydrate_configs=True)
            if not logger:
                raise KeyError(f"Logger {logger_id} not found")
            configs = await crud_configs.get_configs_for_logger(session, logger.get("id"))
            return [cfg.get("id") for cfg in configs] if configs else []
        return await self._with_session(_inner)

    async def get_status(self, since_timestamp: Any = None):
        """Status reports as ServerAPI.get_status() returns them:
        {timestamp: {logger_id: {config, running, failed, pid, errors}}},
        with timestamps in seconds since the epoch. Without since_timestamp,
        each logger's most recent report; with it (seconds since the epoch,
        or a datetime), every report after that time."""
        async def _inner(session):
            since = None if since_timestamp is None else _since_datetime(since_timestamp)
            # {logger_id: [state, ...]}, most recently checked first. Status
            # reports stamp last_checked; timestamp is when the config was
            # chosen, so it isn't the report time.
            states = await crud_logger_config_state.get_status_since_per_logger(session, since)
            if since is None:
                flat = [logger_states[0] for logger_states in states.values() if logger_states]
            else:
                # The CRUD's since is inclusive; the contract is strictly after
                flat = [
                    s for logger_states in states.values() for s in logger_states
                    if _epoch(s["last_checked"]) > since.timestamp()
                ]
            by_datetime = crud_logger_config_state.reformat_status_by_timestamp_with_names(flat)
            return {_epoch(ts): loggers for ts, loggers in by_datetime.items()}
        return await self._with_session(_inner)

    async def get_message_log(self, source=None, user=None, log_level=sys.maxsize, since_timestamp=None):
        """Log messages at or above log_level, as ServerAPI.get_message_log()
        returns them: [(timestamp, source, user, log_level, message), ...],
        oldest first, with timestamps in seconds since the epoch. Without
        since_timestamp, only the most recent matching message; with it,
        every matching message after that time."""
        async def _inner(session):
            since = None if since_timestamp is None else _since_datetime(since_timestamp)
            log_messages = await crud_log_messages.get_log_messages(
                session, source=source, user=user, min_log_level=log_level,
                since=since, limit=1 if since is None else None,
            )
            if since is not None:
                # The CRUD's since is inclusive; the contract is strictly after
                log_messages = [
                    m for m in log_messages if _epoch(m["timestamp"]) > since.timestamp()
                ]
            # Oldest first. SQLite keeps whole seconds, so ties are broken by id.
            log_messages.sort(key=lambda m: (_epoch(m["timestamp"]), m["id"]))
            return [
                (_epoch(m["timestamp"]), m["source"], m["user"], m["log_level"], m["message"])
                for m in log_messages
            ]
        return await self._with_session(_inner)

    ############################################################################
    # -------------------------- Write Methods --------------------------------
    ############################################################################

    async def message_log(self, source, user, log_level, message):
        async def _inner(session):
            log = await crud_log_messages.create_log_message(
                session, source=source, user=user, log_level=log_level, message=message
            )
            logging.warning(log)
        await self._with_transaction(_inner)

    async def update_status(self, status: Dict[str, Dict[str, Any]]):
        async def _inner(session):
            for logger_id, logger_report in status.items():
                config_id = logger_report.get("config")
                error_text = "\n".join(logger_report.get("errors") or []) or None
                await crud_logger_config_state.upsert_state(
                    session,
                    config_id=config_id,
                    logger_id=logger_id,
                    running=logger_report.get("running"),
                    failed=logger_report.get("failed"),
                    pid=logger_report.get("pid"),
                    errors=error_text,
                    update_timestamp=False,
                    checked=True,
                )
        await self._with_transaction(_inner)

    async def set_active_mode(self, mode_id: str):
        async def _inner(session):
            # Get ORM object from CRUD
            mode_obj = await crud_modes.set_active_mode(session, mode_id, return_serialized=False)

            # Now this is safe — iterate ORM relationships
            for cfg in mode_obj.configs:
                await crud_logger_config_state.upsert_state(
                    session,
                    config_id=cfg.id,
                    logger_id=cfg.logger_id,
                    running=False,
                    pid=0,
                )
            await self._touch_last_update(session)
        await self._with_transaction(_inner)

    async def set_active_logger_config(self, logger_id: str, config_id: str):
        async def _inner(session):
            state = await crud_logger_config_state.upsert_state(
                session, config_id=config_id, logger_id=logger_id, running=False, pid=0
            )
            await self._touch_last_update(session)
            return state
        return await self._with_transaction(_inner)

    async def restore_logger_config(
        self, logger_id: str, config_id: str, expected_state: Dict[str, Any]
    ) -> bool:
        """Set logger_id to config_id, but only if nothing has set it since
        it was given expected_state, as set_active_logger_config returned
        it. Returns whether it was set.

        For undoing a temporary change, such as a connection stream's
        pause, without undoing a change someone made meanwhile (#105): a
        new config, a mode change or a load each give the logger a newer
        desired state, as does setting the same config again. Status
        reports don't (update_status leaves the timestamp alone).

        The check and the change are one transaction, so a change between
        them can't be overwritten.
        """
        async def _inner(session):
            # From the database, not the cache, which another process's
            # change reaches only at its next revision check
            result = await session.execute(
                select(LoggerConfigState)
                .where(LoggerConfigState.logger_id == logger_id)
                .order_by(LoggerConfigState.timestamp.desc(), LoggerConfigState.id.desc())
                .limit(1)
            )
            latest = result.scalars().first()
            if (
                latest is None
                or latest.id != expected_state.get("id")
                or expected_state.get("timestamp") is None
                or _epoch(latest.timestamp) != _epoch(expected_state["timestamp"])
            ):
                return False
            await crud_logger_config_state.upsert_state(
                session, config_id=config_id, logger_id=logger_id, running=False, pid=0
            )
            await self._touch_last_update(session)
            return True
        return await self._with_transaction(_inner)

    async def load_configuration(self, configuration: Dict[str, Any], preserve_mode: bool = False):
        """Replace the cruise definition, and give every logger its desired
        config, as OpenRVDAS's own backends do (#101).

        A new load activates the definition's default mode, and each logger
        gets that mode's config. With preserve_mode, used when reloading the
        same file (#102), the active mode is kept if the new definition
        still has it, and each logger keeps the config it was set to if
        that config is still one of its own. Otherwise the logger gets the
        active mode's config. That's Django's preserve_mode, except that a
        logger without a valid old config gets the *active* mode's config,
        not the default mode's. preserve_mode may also be given as a key in
        the definition, which is how Django's views ask for it.
        """
        preserve_mode = preserve_mode or bool(configuration.get("preserve_mode"))
        # The cruise block is optional, as it is to OpenRVDAS's own loaders
        cruise_cfg = configuration.get("cruise") or {}
        if not isinstance(cruise_cfg, dict):
            raise ValueError("The cruise section must be a mapping (id, start, end)")
        cruise_start = _cruise_date("start", cruise_cfg.get("start"))
        cruise_end = _cruise_date("end", cruise_cfg.get("end"))
        loggers_cfg = configuration.get("loggers")
        modes_cfg = configuration.get("modes")
        default_mode_id = configuration.get("default_mode")
        configs_cfg = configuration.get("configs")

        if loggers_cfg is None or modes_cfg is None or configs_cfg is None:
            raise ValueError("Configuration must define loggers, modes, and configs")

        # Sanity validation
        for cfg_id, cfg in configs_cfg.items():
            if cfg is None:
                raise ValueError(f"No logger for config '{cfg_id}'")

        # Refuse, before storing anything, what OpenRVDAS's own backends
        # refuse: a config listed by more than one logger, or a mode that
        # gives a logger a config it doesn't list
        if check_one_logger_per_config is not None:
            problems = check_one_logger_per_config(configuration)
            if problems:
                raise ValueError("; ".join(problems))

        async def _inner(session):
            # What a reload keeps: the active mode, and each logger's config
            old_mode_id: Optional[str] = None
            old_config_ids: Dict[str, str] = {}
            if preserve_mode:
                old_mode = await crud_modes.get_active_mode(session)
                old_mode_id = old_mode["id"] if old_mode else None
                latest = await crud_logger_config_state.get_latest_status_per_logger(session)
                old_config_ids = {
                    logger_id: state["config_id"]
                    for logger_id, state in latest.items()
                    if state.get("config_id")
                }

            # 0. Clear existing modes / loggers / configs so re-loading the same
            #    (or a different) cruise definition doesn't hit UNIQUE violations.
            for mode in await crud_modes.list_modes(session):
                await crud_modes.delete_mode(session, mode["id"])
            for logger in await crud_loggers.list_loggers(session):
                await crud_loggers.delete_logger(session, logger["id"])
            for cfg in await crud_configs.list_configs(session):
                await crud_configs.delete_config(session, cfg["id"])
            # Deleting the loggers removed their states through the
            # database's ON DELETE CASCADE, which the state cache doesn't see
            await crud_logger_config_state._invalidate_prefix(("logger_config_state",))

            # 1. Cruise
            #    Each load replaces the cruise's id, dates and filename, so a
            #    definition without dates doesn't keep the last one's.
            cruise = await crud_cruise.upsert_cruise(
                session,
                cruise_id=str(cruise_cfg.get("id") or "Cruise"),
                start=cruise_start,
                end=cruise_end,
                config_filename=cruise_cfg.get("config_filename")
            )

            # 2. Loggers
            logger_objs = {
                logger_id: await crud_loggers.create_logger(session, id=logger_id)
                for logger_id in loggers_cfg
            }

            # 3. Configs
            logger_config_objs = {
                config_id: await crud_configs.create_config(
                    session,
                    id=config_id,
                    config_json=json.dumps(cfg_body),
                )
                for config_id, cfg_body in configs_cfg.items()
            }

            # 4. Logger ↔ LoggerConfig
            for logger_id, logger_info in loggers_cfg.items():
                for config_id in logger_info["configs"]:
                    await crud_loggers.upsert_config_for_logger(
                        session=session, logger_id=logger_id, config_id=config_id
                    )

            # 5. Modes
            for mode_id in modes_cfg.keys():
                await crud_modes.create_mode(session, id=mode_id)

            # 6. Mode ↔ Logger ↔ LoggerConfig
            for mode_name, logger_map in modes_cfg.items():
                for logger_name, config_name in logger_map.items():
                    await crud_modes.upsert_config_for_mode(
                        session=session,
                        mode_id=mode_name,
                        config_id=config_name,
                    )

            # 7. Default and active mode
            if default_mode_id:
                await crud_modes.set_default_mode(session, default_mode_id)
            active_mode_id = old_mode_id if old_mode_id in modes_cfg else default_mode_id

            # 8. Each logger's desired config, which is what logger_manager
            #    runs (get_logger_configs). Marking the mode active alone
            #    left the new loggers with none, so on a cruise switch the
            #    old loggers kept running and nothing started (#101).
            if active_mode_id:
                await crud_modes.set_active_mode(session, active_mode_id)
                mode_configs = modes_cfg.get(active_mode_id) or {}
                for logger_id, logger_info in loggers_cfg.items():
                    config_id = old_config_ids.get(logger_id)
                    if config_id not in logger_info["configs"]:
                        config_id = mode_configs.get(logger_id)
                    if config_id:
                        await crud_logger_config_state.upsert_state(
                            session,
                            config_id=config_id,
                            logger_id=logger_id,
                            running=False,
                            pid=0,
                        )

            await self._touch_last_update(session)

        await self._with_transaction(_inner)

    async def delete_configuration(self):
        async def _inner(session):
            try:
                await crud_cruise.delete_cruise(session)
                for mode in await crud_modes.list_modes(session):
                    await crud_modes.delete_mode(session, mode["id"])
                for logger in await crud_loggers.list_loggers(session):
                    await crud_loggers.delete_logger(session, logger["id"])
                for cfg in await crud_configs.list_configs(session):
                    await crud_configs.delete_config(session, cfg["id"])
            except Exception:
                logging.exception("Failed to delete configuration")
                raise
            await self._touch_last_update(session)

        await self._with_transaction(_inner)
