from pathlib import Path

import asyncpg
from app.config import settings

_pool: asyncpg.Pool | None = None
_MIGRATION_PATH = Path(__file__).resolve().parent.parent / "migrations" / "001_init.sql"


async def init_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(settings.database_url, min_size=2, max_size=20)
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def get_pool() -> asyncpg.Pool:
    assert _pool is not None, "pool not initialized"
    return _pool


async def run_migrations() -> None:
    pool = get_pool()
    sql = _MIGRATION_PATH.read_text(encoding="utf-8")
    async with pool.acquire() as conn:
        await conn.execute(sql)


async def seed_tenants() -> None:
    """Seed two demo tenants if they do not already exist.

    Keys are fixed test values documented in the README, not secrets for a
    real deployment. In a real system these would be generated and stored
    hashed, never printed in docs.
    """
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO tenants (id, api_key, quota_bytes)
            VALUES ('tenant-a', 'key-tenant-a-devsecret', $1)
            ON CONFLICT (id) DO NOTHING
            """,
            2 * 1024 * 1024 * 1024,
        )
        await conn.execute(
            """
            INSERT INTO tenants (id, api_key, quota_bytes)
            VALUES ('tenant-b', 'key-tenant-b-devsecret', $1)
            ON CONFLICT (id) DO NOTHING
            """,
            5 * 1024 * 1024 * 1024,
        )
