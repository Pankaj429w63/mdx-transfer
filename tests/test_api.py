import asyncio

import pytest

from app.storage import transfer_dir
from tests.conftest import TENANT_A_KEY, TENANT_B_KEY, sha256_hex

A = {"X-API-Key": TENANT_A_KEY}
B = {"X-API-Key": TENANT_B_KEY}


async def start_and_upload(client, data: bytes, chunk_size: int = 1024 * 1024, headers=None):
    headers = headers or A
    total_sha = sha256_hex(data)
    resp = await client.post(
        "/transfers",
        json={
            "tenant": "tenant-a" if headers == A else "tenant-b",
            "filename": "test.bin",
            "size_bytes": len(data),
            "sha256": total_sha,
            "chunk_size": chunk_size,
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    transfer_id = body["transfer_id"]
    total_chunks = body["total_chunks"]
    for i in range(total_chunks):
        start = i * chunk_size
        chunk = data[start : start + chunk_size]
        r = await client.put(
            f"/transfers/{transfer_id}/chunks/{i}",
            content=chunk,
            headers={**headers, "X-Chunk-SHA256": sha256_hex(chunk)},
        )
        assert r.status_code == 200, r.text
    return transfer_id, total_sha


@pytest.mark.asyncio(loop_scope="session")
async def test_requires_api_key(client):
    resp = await client.get("/tenants/me/usage")
    assert resp.status_code == 401


@pytest.mark.asyncio(loop_scope="session")
async def test_rejects_bad_chunk_size(client):
    resp = await client.post(
        "/transfers",
        json={
            "tenant": "tenant-a",
            "filename": "x.bin",
            "size_bytes": 10,
            "sha256": "0" * 64,
            "chunk_size": 999999999,
        },
        headers=A,
    )
    assert resp.status_code == 422


@pytest.mark.asyncio(loop_scope="session")
async def test_full_upload_and_download(client):
    data = bytes(range(256)) * 5000  # 1.28 MB, spans 2 chunks of 1 MiB
    transfer_id, total_sha = await start_and_upload(client, data, chunk_size=1024 * 1024)

    status = await client.get(f"/transfers/{transfer_id}", headers=A)
    assert status.json()["received_chunks"] == "0-1"

    comp = await client.post(f"/transfers/{transfer_id}/complete", headers=A)
    assert comp.status_code == 200, comp.text
    assert comp.json()["sha256"] == total_sha

    # idempotent second complete
    comp2 = await client.post(f"/transfers/{transfer_id}/complete", headers=A)
    assert comp2.status_code == 200
    assert comp2.json()["sha256"] == total_sha

    dl = await client.get(f"/files/{transfer_id}", headers=A)
    assert dl.status_code == 200
    assert dl.content == data

    ranged = await client.get(
        f"/files/{transfer_id}", headers={**A, "Range": "bytes=0-9"}
    )
    assert ranged.status_code == 206
    assert ranged.content == data[0:10]


@pytest.mark.asyncio(loop_scope="session")
async def test_tenant_isolation(client):
    data = b"hello world" * 100
    transfer_id, _ = await start_and_upload(client, data)
    await client.post(f"/transfers/{transfer_id}/complete", headers=A)

    resp = await client.get(f"/files/{transfer_id}", headers=B)
    assert resp.status_code == 404
    resp2 = await client.get(f"/transfers/{transfer_id}", headers=B)
    assert resp2.status_code == 404


@pytest.mark.asyncio(loop_scope="session")
async def test_wrong_chunk_hash_rejected(client):
    resp = await client.post(
        "/transfers",
        json={
            "tenant": "tenant-a",
            "filename": "x.bin",
            "size_bytes": 10,
            "sha256": sha256_hex(b"0123456789"),
            "chunk_size": 1024 * 1024,
        },
        headers=A,
    )
    transfer_id = resp.json()["transfer_id"]
    r = await client.put(
        f"/transfers/{transfer_id}/chunks/0",
        content=b"0123456789",
        headers={**A, "X-Chunk-SHA256": "0" * 64},
    )
    assert r.status_code == 422


@pytest.mark.asyncio(loop_scope="session")
async def test_duplicate_and_conflicting_chunk(client):
    chunk = b"a" * 10
    resp = await client.post(
        "/transfers",
        json={
            "tenant": "tenant-a",
            "filename": "x.bin",
            "size_bytes": 10,
            "sha256": sha256_hex(chunk),
            "chunk_size": 1024 * 1024,
        },
        headers=A,
    )
    transfer_id = resp.json()["transfer_id"]
    headers = {**A, "X-Chunk-SHA256": sha256_hex(chunk)}
    r1 = await client.put(f"/transfers/{transfer_id}/chunks/0", content=chunk, headers=headers)
    assert r1.status_code == 200
    r2 = await client.put(f"/transfers/{transfer_id}/chunks/0", content=chunk, headers=headers)
    assert r2.status_code == 200  # same bytes again: no-op

    other = b"b" * 10
    r3 = await client.put(
        f"/transfers/{transfer_id}/chunks/0",
        content=other,
        headers={**A, "X-Chunk-SHA256": sha256_hex(other)},
    )
    assert r3.status_code == 409


@pytest.mark.asyncio(loop_scope="session")
async def test_quota_enforced_under_concurrency(client):
    usage = (await client.get("/tenants/me/usage", headers=B)).json()
    remaining = usage["quota_bytes"] - usage["used_bytes"] - usage["reserved_bytes"]
    chunk_size = 1024 * 1024
    # size each request so that only floor(remaining / size) of 20 can fit
    size = remaining // 8  # so only 8 of 20 should succeed

    async def attempt():
        resp = await client.post(
            "/transfers",
            json={
                "tenant": "tenant-b",
                "filename": "q.bin",
                "size_bytes": size,
                "sha256": "0" * 64,
                "chunk_size": chunk_size,
            },
            headers=B,
        )
        return resp.status_code

    results = await asyncio.gather(*[attempt() for _ in range(20)])
    ok = sum(1 for r in results if r == 200)
    rejected = sum(1 for r in results if r == 409)
    assert ok == 8, results
    assert ok + rejected == 20

    usage_after = (await client.get("/tenants/me/usage", headers=B)).json()
    assert usage_after["reserved_bytes"] == ok * size
    assert usage_after["used_bytes"] + usage_after["reserved_bytes"] <= usage_after["quota_bytes"]


@pytest.mark.asyncio(loop_scope="session")
async def test_abandoned_transfer_cleaned_up(client):
    usage_before = (await client.get("/tenants/me/usage", headers=A)).json()
    resp = await client.post(
        "/transfers",
        json={
            "tenant": "tenant-a",
            "filename": "abandoned.bin",
            "size_bytes": 1024,
            "sha256": "0" * 64,
            "chunk_size": 1024 * 1024,
        },
        headers=A,
    )
    transfer_id = resp.json()["transfer_id"]
    usage_after_reserve = (await client.get("/tenants/me/usage", headers=A)).json()
    assert usage_after_reserve["reserved_bytes"] == usage_before["reserved_bytes"] + 1024

    # ABANDONED_TRANSFER_SECONDS=2 and CLEANUP_INTERVAL_SECONDS=1 in conftest.
    # Other tests may also have leftover incomplete transfers that become
    # stale around the same time, so we only assert about our own 1024
    # bytes, not the tenant's total (which other concurrent cleanups can
    # also change).
    await asyncio.sleep(4)

    status = await client.get(f"/transfers/{transfer_id}", headers=A)
    assert status.status_code == 404

    usage_after = (await client.get("/tenants/me/usage", headers=A)).json()
    assert usage_after["reserved_bytes"] <= usage_after_reserve["reserved_bytes"] - 1024


@pytest.mark.asyncio(loop_scope="session")
async def test_signed_link_download_and_revoke(client):
    data = b"link test data" * 10
    transfer_id, _ = await start_and_upload(client, data)
    await client.post(f"/transfers/{transfer_id}/complete", headers=A)

    link = await client.post(
        f"/files/{transfer_id}/links", json={"ttl_seconds": 60}, headers=A
    )
    assert link.status_code == 200
    url = link.json()["url"]

    dl = await client.get(url)
    assert dl.status_code == 200
    assert dl.content == data

    tampered = url + "x"
    bad = await client.get(tampered)
    assert bad.status_code == 403

    revoke = await client.delete(f"/files/{transfer_id}/links", headers=A)
    assert revoke.status_code == 200

    after_revoke = await client.get(url)
    assert after_revoke.status_code == 403


@pytest.mark.asyncio(loop_scope="session")
async def test_invalid_inputs_and_chunk_cleanup(client):
    bad_uuid = await client.get("/transfers/not-a-uuid", headers=A)
    assert bad_uuid.status_code == 422

    bad_file_uuid = await client.get("/files/not-a-uuid", headers=A)
    assert bad_file_uuid.status_code == 422

    bad_sha = await client.post(
        "/transfers",
        json={
            "tenant": "tenant-a",
            "filename": "x.bin",
            "size_bytes": 10,
            "sha256": "z" * 64,
            "chunk_size": 1024 * 1024,
        },
        headers=A,
    )
    assert bad_sha.status_code == 422

    data = b"cleanup and range check" * 20
    transfer_id, _ = await start_and_upload(client, data)
    comp = await client.post(f"/transfers/{transfer_id}/complete", headers=A)
    assert comp.status_code == 200
    assert not transfer_dir(transfer_id).exists()

    bad_range = await client.get(
        f"/files/{transfer_id}", headers={**A, "Range": "bytes=abc-def"}
    )
    assert bad_range.status_code == 416

    multi_range = await client.get(
        f"/files/{transfer_id}", headers={**A, "Range": "bytes=0-1,2-3"}
    )
    assert multi_range.status_code == 416
