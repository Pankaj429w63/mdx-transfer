from fastapi import APIRouter, Depends

from app.auth import require_tenant
from app.db import get_pool
from app.schemas import UsageResponse

router = APIRouter()


@router.get("/tenants/me/usage", response_model=UsageResponse)
async def usage(tenant_id: str = Depends(require_tenant)):
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT quota_bytes, used_bytes, reserved_bytes FROM tenants WHERE id = $1",
            tenant_id,
        )
    return UsageResponse(**dict(row))
