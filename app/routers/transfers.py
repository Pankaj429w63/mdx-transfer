import asyncio
import math
import re
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth import require_tenant
from app.config import settings
from app.db import get_pool
from app.ranges import compact_ranges
from app.schemas import (
    CompleteResponse,
    StartTransferRequest,
    StartTransferResponse,
    TransferStatusResponse,
)
from app.storage import (
    assemble_file_async,
    chunk_path,
    cleanup_transfer_files_async,
    ensure_dirs,
    file_path,
    files_dir,
    sha256_of_bytes,
    write_chunk_atomic,
)

router = APIRouter()
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@router.post("/transfers", response_model=StartTransferResponse)
async def start_transfer(body: StartTransferRequest, tenant_id: str = Depends(require_tenant)):
    if body.tenant != tenant_id:
        # The header's tenant is the source of truth; a mismatched body is
        # rejected rather than silently overridden.
        raise HTTPException(status_code=403, detail="tenant does not match API key")
    if not (settings.min_chunk_size <= body.chunk_size <= settings.max_chunk_size):
        raise HTTPException(status_code=422, detail="chunk_size must be 1..16 MiB")

    total_chunks = math.ceil(body.size_bytes / body.chunk_size)

    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Atomic, race-safe quota reservation: this single UPDATE is
            # evaluated under Postgres's row lock, so N concurrent requests
            # against the same tenant row are serialized by the database
            # itself -- exactly the guarantee asked about in decisions.md Q2.
            row = await conn.fetchrow(
                """
                UPDATE tenants
                SET reserved_bytes = reserved_bytes + $1
                WHERE id = $2
                  AND quota_bytes >= used_bytes + reserved_bytes + $1
                RETURNING id
                """,
                body.size_bytes,
                tenant_id,
            )
            if row is None:
                raise HTTPException(status_code=409, detail="quota exceeded")

            transfer_row = await conn.fetchrow(
                """
                INSERT INTO transfers
                    (tenant_id, filename, size_bytes, sha256, chunk_size, total_chunks)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING id
                """,
                tenant_id,
                body.filename,
                body.size_bytes,
                body.sha256,
                body.chunk_size,
                total_chunks,
            )
    transfer_id = str(transfer_row["id"])
    await asyncio.to_thread(ensure_dirs, transfer_id)
    return StartTransferResponse(transfer_id=transfer_id, total_chunks=total_chunks)


@router.put("/transfers/{transfer_id}/chunks/{n}")
async def upload_chunk(
    transfer_id: UUID,
    n: int,
    request: Request,
    tenant_id: str = Depends(require_tenant),
):
    x_chunk_sha256 = request.headers.get("x-chunk-sha256")
    if not x_chunk_sha256 or not _SHA256_RE.fullmatch(x_chunk_sha256):
        raise HTTPException(
            status_code=422, detail="X-Chunk-SHA256 header must be a 64-char hex string"
        )
    tid = str(transfer_id)
    body = await request.body()

    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # SELECT ... FOR UPDATE serializes this chunk write against:
            #  - another parallel write to a *different* chunk of the same
            #    transfer (last_activity bump), and
            #  - the abandoned-transfer cleanup job, which also takes this
            #    row lock before deleting it (decisions.md Q3).
            transfer = await conn.fetchrow(
                """
                SELECT * FROM transfers
                WHERE id = $1 AND tenant_id = $2
                FOR UPDATE
                """,
                transfer_id,
                tenant_id,
            )
            if transfer is None:
                raise HTTPException(status_code=404, detail="transfer not found")
            if transfer["state"] != "uploading":
                raise HTTPException(status_code=409, detail="transfer is not accepting chunks")
            if n < 0 or n >= transfer["total_chunks"]:
                raise HTTPException(status_code=422, detail="chunk index out of range")

            is_last = n == transfer["total_chunks"] - 1
            expected_size = (
                transfer["size_bytes"] - transfer["chunk_size"] * (transfer["total_chunks"] - 1)
                if is_last
                else transfer["chunk_size"]
            )
            if len(body) != expected_size:
                raise HTTPException(status_code=422, detail="wrong chunk size")

            actual_sha = sha256_of_bytes(body)
            if actual_sha != x_chunk_sha256.lower():
                raise HTTPException(status_code=422, detail="chunk hash mismatch")

            existing = await conn.fetchrow(
                "SELECT sha256 FROM chunks WHERE transfer_id = $1 AND chunk_index = $2",
                transfer_id,
                n,
            )
            if existing is not None:
                if existing["sha256"] == actual_sha:
                    await conn.execute(
                        "UPDATE transfers SET last_activity = now() WHERE id = $1",
                        transfer_id,
                    )
                    return {"status": "ok", "note": "duplicate chunk, no change"}
                else:
                    raise HTTPException(
                        status_code=409, detail="chunk already stored with different content"
                    )

            await write_chunk_atomic(chunk_path(tid, n), body)
            await conn.execute(
                """
                INSERT INTO chunks (transfer_id, chunk_index, size_bytes, sha256)
                VALUES ($1, $2, $3, $4)
                """,
                transfer_id,
                n,
                len(body),
                actual_sha,
            )
            await conn.execute(
                "UPDATE transfers SET last_activity = now() WHERE id = $1", transfer_id
            )
    return {"status": "ok"}


@router.get("/transfers/{transfer_id}", response_model=TransferStatusResponse)
async def transfer_status(transfer_id: UUID, tenant_id: str = Depends(require_tenant)):
    pool = get_pool()
    async with pool.acquire() as conn:
        transfer = await conn.fetchrow(
            "SELECT * FROM transfers WHERE id = $1 AND tenant_id = $2",
            transfer_id,
            tenant_id,
        )
        if transfer is None:
            raise HTTPException(status_code=404, detail="transfer not found")
        rows = await conn.fetch(
            "SELECT chunk_index FROM chunks WHERE transfer_id = $1 ORDER BY chunk_index",
            transfer_id,
        )
    indices = [r["chunk_index"] for r in rows]
    return TransferStatusResponse(
        transfer_id=str(transfer_id),
        state=transfer["state"],
        size_bytes=transfer["size_bytes"],
        total_chunks=transfer["total_chunks"],
        received_chunks=compact_ranges(indices),
    )


@router.post("/transfers/{transfer_id}/complete", response_model=CompleteResponse)
async def complete_transfer(transfer_id: UUID, tenant_id: str = Depends(require_tenant)):
    tid = str(transfer_id)
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            transfer = await conn.fetchrow(
                "SELECT * FROM transfers WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
                transfer_id,
                tenant_id,
            )
            if transfer is None:
                raise HTTPException(status_code=404, detail="transfer not found")

            if transfer["state"] == "completed":
                # Idempotent: a retried or concurrent second call to
                # /complete just returns the existing result, no re-assembly
                # (decisions.md Q1/Q3).
                existing_file = await conn.fetchrow(
                    "SELECT * FROM files WHERE id = $1", transfer_id
                )
                return CompleteResponse(
                    file_id=str(existing_file["id"]),
                    size_bytes=existing_file["size_bytes"],
                    sha256=existing_file["sha256"],
                )
            if transfer["state"] != "uploading":
                raise HTTPException(status_code=409, detail="transfer cannot be completed")

            count_row = await conn.fetchrow(
                "SELECT count(*) AS c FROM chunks WHERE transfer_id = $1", transfer_id
            )
            if count_row["c"] != transfer["total_chunks"]:
                raise HTTPException(status_code=422, detail="not all chunks received")

            dest = file_path(tid)
            await asyncio.to_thread(files_dir().mkdir, parents=True, exist_ok=True)
            actual_sha = await assemble_file_async(
                tid,
                transfer["total_chunks"],
                dest,
                expected_sha256=transfer["sha256"],
            )

            if actual_sha != transfer["sha256"]:
                raise HTTPException(
                    status_code=422, detail="whole-file hash mismatch; transfer stays resumable"
                )

            # The file became visible to GET /files/{id} the instant
            # os.replace() ran inside assemble_file(); everything from here
            # down is bookkeeping, not visibility.
            await conn.execute(
                """
                INSERT INTO files (id, tenant_id, filename, size_bytes, sha256, path)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (id) DO NOTHING
                """,
                transfer_id,
                tenant_id,
                transfer["filename"],
                transfer["size_bytes"],
                actual_sha,
                str(dest),
            )
            await conn.execute(
                """
                UPDATE tenants
                SET reserved_bytes = reserved_bytes - $1, used_bytes = used_bytes + $1
                WHERE id = $2
                """,
                transfer["size_bytes"],
                tenant_id,
            )
            await conn.execute(
                "UPDATE transfers SET state = 'completed' WHERE id = $1", transfer_id
            )

    # Remove raw chunk files on disk once DB commit succeeds so storage is not doubled.
    await cleanup_transfer_files_async(tid)
    return CompleteResponse(
        file_id=tid, size_bytes=transfer["size_bytes"], sha256=actual_sha
    )
