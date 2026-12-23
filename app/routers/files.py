from datetime import datetime, timezone
from pathlib import Path
import time
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.auth import require_tenant
from app.config import settings
from app.db import get_pool
from app.links import make_token, verify_token
from app.schemas import CreateLinkRequest, CreateLinkResponse
from app.storage import CHUNK_BUF

router = APIRouter()


def _etag_for(file_row) -> str:
    return f'"{file_row["sha256"]}"'


async def _resolve_file(file_id: UUID, tenant_id: str | None, token: str | None):
    fid = str(file_id)
    pool = get_pool()
    async with pool.acquire() as conn:
        file_row = await conn.fetchrow("SELECT * FROM files WHERE id = $1", file_id)
        if file_row is None:
            raise HTTPException(status_code=404, detail="file not found")

        if tenant_id is not None:
            if file_row["tenant_id"] != tenant_id:
                raise HTTPException(status_code=404, detail="file not found")
            return file_row

        # No API key: must be a valid, unexpired, unrevoked signed link.
        if not token or not verify_token(fid, token):
            raise HTTPException(status_code=403, detail="invalid or expired link")
        link_row = await conn.fetchrow(
            "SELECT * FROM download_links WHERE token = $1 AND file_id = $2",
            token,
            file_id,
        )
        if link_row is None or link_row["revoked"]:
            raise HTTPException(status_code=403, detail="link revoked or unknown")
        if link_row["expires_at"] < datetime.now(timezone.utc):
            raise HTTPException(status_code=403, detail="link expired")
        return file_row


def _parse_range(range_header: str, size: int):
    # bytes=0-99 | bytes=500- | bytes=-500
    if size <= 0:
        return None
    unit, sep, spec = range_header.partition("=")
    if not sep or unit.strip().lower() != "bytes" or "," in spec or "-" not in spec:
        return None
    start_s, _, end_s = spec.strip().partition("-")
    start_s = start_s.strip()
    end_s = end_s.strip()
    if start_s == "" and end_s == "":
        return None
    try:
        if start_s == "":
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start = max(size - suffix, 0)
            end = size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s != "" else size - 1
    except ValueError:
        return None
    if start > end or start < 0 or end >= size:
        return None
    return start, end


@router.get("/files/{file_id}")
async def download_file(
    file_id: UUID,
    request: Request,
    x_api_key: str | None = Header(default=None),
    token: str | None = None,
):
    tenant_id = None
    if x_api_key:
        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT id FROM tenants WHERE api_key = $1", x_api_key)
        if row is None:
            raise HTTPException(status_code=401, detail="invalid API key")
        tenant_id = row["id"]

    file_row = await _resolve_file(file_id, tenant_id, token)
    size = file_row["size_bytes"]
    etag = _etag_for(file_row)
    path = Path(file_row["path"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="file missing from storage")

    range_header = request.headers.get("range")
    if_range = request.headers.get("if-range")
    use_range = range_header is not None and (if_range is None or if_range == etag)

    headers = {"ETag": etag, "Accept-Ranges": "bytes"}

    if use_range:
        parsed = _parse_range(range_header, size)
        if parsed is None:
            raise HTTPException(
                status_code=416,
                detail="invalid range",
                headers={"Content-Range": f"bytes */{size}"},
            )
        start, end = parsed
        length = end - start + 1

        def stream_range():
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(CHUNK_BUF, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(length)
        return StreamingResponse(
            stream_range(), status_code=206, headers=headers, media_type="application/octet-stream"
        )

    def stream_all():
        with open(path, "rb") as f:
            while True:
                chunk = f.read(CHUNK_BUF)
                if not chunk:
                    break
                yield chunk

    headers["Content-Length"] = str(size)
    return StreamingResponse(
        stream_all(), status_code=200, headers=headers, media_type="application/octet-stream"
    )


@router.post("/files/{file_id}/links", response_model=CreateLinkResponse)
async def create_link(
    file_id: UUID, body: CreateLinkRequest, tenant_id: str = Depends(require_tenant)
):
    if body.ttl_seconds > settings.max_link_ttl_seconds:
        raise HTTPException(status_code=422, detail="ttl_seconds must be <= 3600")

    fid = str(file_id)
    pool = get_pool()
    async with pool.acquire() as conn:
        file_row = await conn.fetchrow(
            "SELECT * FROM files WHERE id = $1 AND tenant_id = $2", file_id, tenant_id
        )
        if file_row is None:
            raise HTTPException(status_code=404, detail="file not found")

        expires_at_epoch = int(time.time()) + body.ttl_seconds
        token = make_token(fid, expires_at_epoch)
        expires_at_dt = datetime.fromtimestamp(expires_at_epoch, tz=timezone.utc)
        await conn.execute(
            "INSERT INTO download_links (token, file_id, expires_at) VALUES ($1, $2, $3)",
            token,
            file_id,
            expires_at_dt,
        )
    return CreateLinkResponse(
        url=f"/files/{fid}?token={token}", expires_at=expires_at_dt.isoformat()
    )


@router.delete("/files/{file_id}/links")
async def revoke_links(file_id: UUID, tenant_id: str = Depends(require_tenant)):
    pool = get_pool()
    async with pool.acquire() as conn:
        file_row = await conn.fetchrow(
            "SELECT id FROM files WHERE id = $1 AND tenant_id = $2", file_id, tenant_id
        )
        if file_row is None:
            raise HTTPException(status_code=404, detail="file not found")
        await conn.execute(
            "UPDATE download_links SET revoked = true WHERE file_id = $1", file_id
        )
    return {"status": "ok"}
