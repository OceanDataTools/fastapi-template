"""The revision counter that tells other processes the data changed.

Each process caches reads (CachedAsyncCRUDBase), and the updates WebSocket
tells browsers to reload; both notice another process's change by watching
last_update. They compare an integer revision, which every change
increments in the database itself, rather than the row's timestamp:
SQLite's CURRENT_TIMESTAMP has one-second resolution, so a second change
within the same second as one already seen looked like no change at all,
and a "stop this logger" could be missed until some later change (#104).
"""

from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models_openrvdas import LastUpdate


async def bump_revision(session: AsyncSession) -> None:
    """Record that the data changed, in the caller's transaction.

    The increment is done by the database (UPDATE ... SET revision =
    revision + 1), so changes in two processes can't both write the same
    revision. The migration creates the row; it's inserted here only on a
    database built without migrations, such as the tests'.
    """
    result = await session.execute(
        update(LastUpdate)
        .values(revision=LastUpdate.revision + 1, timestamp=func.now())
        .execution_options(synchronize_session=False)
    )
    if not result.rowcount:  # type: ignore[attr-defined]
        session.add(LastUpdate(revision=1))
    await session.flush()


async def current_revision(session: AsyncSession) -> Optional[int]:
    """The latest revision, or None if nothing has been recorded yet."""
    result = await session.execute(select(func.max(LastUpdate.revision)))
    return result.scalar_one_or_none()
