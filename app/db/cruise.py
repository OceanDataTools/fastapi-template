from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import CachedAsyncCRUDBase, CacheKey
from app.models_openrvdas import Cruise


class CruiseCRUD(CachedAsyncCRUDBase):
    """
    Singleton Cruise record CRUD with serialized caching.
    """

    _cache_key: CacheKey = ("cruise", "singleton")

    # ---------- serialization ----------
    def _serialize_cruise(self, cruise: Cruise) -> Dict[str, Any]:
        return {
            "id": cruise.id,
            "start": cruise.start,
            "end": cruise.end,
            "config_filename": cruise.config_filename,
            "config_mtime_baseline": cruise.config_mtime_baseline,
            "loaded_time": cruise.loaded_time,
        }

    # ---------- read ----------
    async def get_cruise(self, session: AsyncSession) -> Optional[Dict[str, Any]]:
        cached = await self._get(self._cache_key, session)
        if cached is not None:
            return cached

        result = await session.execute(select(Cruise))
        cruise = result.scalars().first()
        if cruise is None:
            return None

        serialized = self._serialize_cruise(cruise)
        await self._set(self._cache_key, serialized)
        return serialized

    # ---------- write ----------
    async def upsert_cruise(
        self,
        session: AsyncSession,
        cruise_id: str,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
        config_filename: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create the cruise, or replace the existing one's id, dates and
        config filename: called each time a cruise definition is loaded, so
        a value the new definition leaves out is cleared, not kept."""
        if start is not None and end is not None and start > end:
            raise ValueError(
                f"Cruise start time ({start}) cannot be after end time ({end})"
            )

        result = await session.execute(select(Cruise))
        cruise: Optional[Cruise] = result.scalar_one_or_none()

        # Called whenever a cruise definition is loaded, so stamp it as loaded
        # now. logger_manager watches loaded_time to notice a (re)load, and
        # the column's server default only applies when the row is created.
        loaded_time = datetime.now(timezone.utc)

        if cruise is None:
            cruise = Cruise(
                id=cruise_id,
                start=start,
                end=end,
                config_filename=config_filename,
                loaded_time=loaded_time,
            )
            session.add(cruise)
        else:
            cruise.id = cruise_id
            cruise.start = start
            cruise.end = end
            cruise.config_filename = config_filename
            cruise.loaded_time = loaded_time

        await session.flush()

        serialized = self._serialize_cruise(cruise)
        await self._invalidate(self._cache_key)
        return serialized

    async def set_config_mtime_baseline(
        self, session: AsyncSession, mtime: Optional[float]
    ) -> None:
        result = await session.execute(select(Cruise))
        cruise: Optional[Cruise] = result.scalar_one_or_none()
        if cruise is None:
            return
        cruise.config_mtime_baseline = mtime
        await session.flush()
        await self._invalidate(self._cache_key)

    async def delete_cruise(self, session: AsyncSession) -> None:
        result = await session.execute(select(Cruise))
        cruise: Optional[Cruise] = result.scalar_one_or_none()
        if cruise is None:
            raise NoResultFound("No Cruise record found to delete.")

        await session.delete(cruise)
        await session.flush()
        await self._invalidate(self._cache_key)
