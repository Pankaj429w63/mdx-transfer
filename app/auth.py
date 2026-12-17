from fastapi import Header, HTTPException
from app.db import get_pool


async def require_tenant(x_api_key: str | None = Header(default=None)) -> str:
    """Resolve the X-API-Key header to a tenant id.

    Every request except signed download links must carry this header.
    An unknown or missing key is rejected before any tenant-scoped id is
    even looked up, so one tenant can never learn whether another
    tenant's id exists.
    """
    if not x_api_key:
        raise HTTPException(status_code=401, detail="missing X-API-Key header")
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM tenants WHERE api_key = $1", x_api_key
        )
    if row is None:
        raise HTTPException(status_code=401, detail="invalid API key")
    return row["id"]
