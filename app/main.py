import asyncio
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI

from app.cleanup import cleanup_loop
from app.db import close_pool, get_pool, init_pool, run_migrations, seed_tenants
from app.routers import files, tenants, transfers
from app.storage import (
    cleanup_transfer_files_async,
    file_path,
    sha256_of_file_async,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("startup")


async def reconcile_crash_state() -> None:
    """Startup recovery (decisions.md Q1/Q3).

    The only window where the database and the filesystem can disagree
    after a crash is: assemble_file() already renamed the final file into
    place (so it is visible to GET /files/{id}), but the process was
    killed before the follow-up UPDATE/INSERT that marks the transfer
    'completed' was committed. We find any such transfer, verify the
    file's hash, and either finish the DB transition (hash matches) or
    delete the stray file (it does not -- which should not happen, but we
    never leave a mismatched file reachable).
    """
    pool = get_pool()
    async with pool.acquire() as conn:
        candidates = await conn.fetch("SELECT * FROM transfers WHERE state = 'uploading'")
    for transfer in candidates:
        transfer_uuid = transfer["id"]
        transfer_id = str(transfer_uuid)
        path = file_path(transfer_id)
        if not path.exists():
            continue
        actual_sha = await sha256_of_file_async(path)
        reconciled = False
        async with pool.acquire() as conn:
            async with conn.transaction():
                if actual_sha == transfer["sha256"]:
                    await conn.execute(
                        """
                        INSERT INTO files (id, tenant_id, filename, size_bytes, sha256, path)
                        VALUES ($1, $2, $3, $4, $5, $6)
                        ON CONFLICT (id) DO NOTHING
                        """,
                        transfer_uuid,
                        transfer["tenant_id"],
                        transfer["filename"],
                        transfer["size_bytes"],
                        actual_sha,
                        str(path),
                    )
                    await conn.execute(
                        """
                        UPDATE tenants
                        SET reserved_bytes = reserved_bytes - $1, used_bytes = used_bytes + $1
                        WHERE id = $2
                        """,
                        transfer["size_bytes"],
                        transfer["tenant_id"],
                    )
                    await conn.execute(
                        "UPDATE transfers SET state = 'completed' WHERE id = $1",
                        transfer_uuid,
                    )
                    reconciled = True
                    logger.warning("reconciled crash-interrupted complete for %s", transfer_id)
                else:
                    await asyncio.to_thread(path.unlink, True)
                    logger.warning(
                        "removed stray mismatched file for transfer %s after crash", transfer_id
                    )
        if reconciled:
            await cleanup_transfer_files_async(transfer_id)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_pool()
    await run_migrations()
    await seed_tenants()
    await reconcile_crash_state()
    stop_event = asyncio.Event()
    cleanup_task = asyncio.create_task(cleanup_loop(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        await cleanup_task
        await close_pool()


app = FastAPI(title="IMDX Transfer Service", lifespan=lifespan)
app.include_router(transfers.router)
app.include_router(files.router)
app.include_router(tenants.router)


@app.get("/health")
async def health():
    return {"status": "ok"}
