import asyncio
import time
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.last_update import bump_revision, current_revision

CacheKey = Tuple[Any, ...]


class CachedAsyncCRUDBase:
    """
    Async cache base class for small, semi-static reference data.
    Caches serialized DTOs only. Safe for multi-worker reads.

    Uses the DB-backed LastUpdate revision for cross-process invalidation.
    Revision checks are throttled to avoid excessive DB hits.
    """

    def __init__(self, check_interval: float = 1.0):
        self._cache: Dict[CacheKey, Any] = {}
        self._lock = asyncio.Lock()

        # Last known LastUpdate revision
        self._last_revision: Optional[int] = None

        # Throttling for DB revision checks
        self._last_checked: Optional[float] = None
        self._check_interval = check_interval  # seconds

    # ---------- Low-level cache operations ----------

    async def _get(
        self, key: CacheKey, session: Optional[AsyncSession] = None
    ) -> Optional[Any]:
        """
        Return cached value or None.

        If `session` is provided, periodically check LastUpdate
        to invalidate stale cache across workers.
        """

        db_revision: Optional[int] = None

        # ---- FIX 1 + 2: DB query outside lock + throttled checks ----
        if session:
            now = time.monotonic()

            if (
                self._last_checked is None
                or now - self._last_checked > self._check_interval
            ):
                db_revision = await current_revision(session)

                self._last_checked = now

        # ---- Lock only protects in-memory state ----
        async with self._lock:
            # Any other revision means another process changed the data.
            # (Not "greater": a database rebuilt from scratch starts over.)
            if db_revision is not None and db_revision != self._last_revision:
                self._cache.clear()
                self._last_revision = db_revision

            return self._cache.get(key)

    async def _get_by_prefix(self, prefix: Tuple[Any, ...]) -> List[Any]:
        """
        Return all cached values whose keys start with `prefix`.

        Example:
            prefix = ("config",)

        Matches:

            ("config", "all")
            ("config", "id", 1)
            ("config", "name", "alpha")
        """

        async with self._lock:
            return [
                value
                for key, value in self._cache.items()
                if key[: len(prefix)] == prefix
            ]

    async def _get_items_by_prefix(
        self, prefix: Tuple[Any, ...]
    ) -> List[Tuple[CacheKey, Any]]:
        async with self._lock:
            return [
                (key, value)
                for key, value in self._cache.items()
                if key[: len(prefix)] == prefix
            ]

    async def _set(self, key: CacheKey, value: Any) -> None:
        """
        Store a value in cache. Only stores serialized DTOs, no ORM objects.
        """
        async with self._lock:
            self._cache[key] = value

    async def _invalidate(self, *keys: CacheKey) -> None:
        """
        Invalidate specific keys, or entire cache if no keys given.
        """
        async with self._lock:
            if not keys:
                # ---- FIX 3: Reset timestamp on full invalidate ----
                self._cache.clear()
                self._last_revision = None
                self._last_checked = None
            else:
                for key in keys:
                    self._cache.pop(key, None)

    async def _invalidate_prefix(self, prefix: Tuple[Any, ...]) -> None:
        """
        Invalidate all keys that start with the given prefix.
        """
        async with self._lock:
            to_delete = [k for k in self._cache if k[: len(prefix)] == prefix]
            for k in to_delete:
                self._cache.pop(k, None)

    # ---------- Serialization helpers (for subclasses) ----------

    def _serialize(self, obj: Any) -> Any:
        """
        Subclasses override this to convert ORM objects into DTOs.
        """
        raise NotImplementedError

    # ---------- Cache update helpers (for subclasses) ----------

    async def _touch_last_update(self, session: AsyncSession):
        """
        Bumps the LastUpdate revision so caches know that data has changed.
        """
        await bump_revision(session)
