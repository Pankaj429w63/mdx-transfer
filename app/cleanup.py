"""Background job: delete transfers nobody has touched for a while.

Race safety (decisions.md Q3): this job takes the same `SELECT ... FOR
UPDATE` row lock on a transfer that chunk uploads and /complete take. So a
chunk that is "in flight" at the moment the cleanup job wakes up either:

  - already holds the lock (it got there first) -> the cleanup job's
    SELECT ... FOR UPDATE blocks until the chunk's transaction commits,
    then re-reads last_activity, sees it is fresh, and skips the row; or
  - arrives after cleanup already holds the lock and has committed the
    delete -> the chunk's own SELECT ... FOR UPDATE finds no row and the
    chunk upload cleanly returns 404.

There is no window where both run "at the same time" against the same row.
"""
import asyncio
import logging

from app.config import settings
from app.db import get_pool
from app.storage import cleanup_transfer_files_async

logger = logging.getLogger("cleanup")


async def cleanup_once() -> int:
    pool = get_pool()
    deleted = 0
    ttl = settings.abandoned_transfer_seconds
    async with pool.acquire() as conn:
        stale_ids = await conn.fetch(
            """
            SELECT id FROM transfers
            WHERE state = 'uploading'
              AND last_activity < now() - ($1::int * interval '1 second')
            """,
            ttl,
        )
        for rec in stale_ids:
            transfer_uuid = rec["id"]
            transfer_id = str(transfer_uuid)
            async with conn.transaction():
                transfer = await conn.fetchrow(
                    "SELECT * FROM transfers WHERE id = $1 FOR UPDATE", transfer_uuid
                )
                if transfer is None:
                    continue  # already completed/deleted concurrently
                if transfer["state"] != "uploading":
                    continue
                # Re-check staleness now that we hold the lock: a chunk may
                # have refreshed last_activity between the outer SELECT and
                # acquiring this row lock.
                still_stale = await conn.fetchval(
                    """
                    SELECT (last_activity < now() - ($1::int * interval '1 second'))
                    FROM transfers WHERE id = $2
                    """,
                    ttl,
                    transfer_uuid,
                )
                if not still_stale:
                    continue

                await conn.execute(
                    "UPDATE tenants SET reserved_bytes = reserved_bytes - $1 WHERE id = $2",
                    transfer["size_bytes"],
                    transfer["tenant_id"],
                )
                await conn.execute("DELETE FROM transfers WHERE id = $1", transfer_uuid)
            await cleanup_transfer_files_async(transfer_id)
            deleted += 1
            logger.info("cleaned up abandoned transfer %s", transfer_id)
    return deleted


async def cleanup_loop(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            await cleanup_once()
        except Exception:
            logger.exception("cleanup pass failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.cleanup_interval_seconds)
        except asyncio.TimeoutError:
            pass
