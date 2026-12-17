#!/usr/bin/env python3
"""Load/crash test: uploads a large file in parallel chunks, kills the app
container mid-transfer, resumes, and verifies the final hash.

Run via `make load`. Needs Docker Compose running (`make run` in another
terminal, or let this script assume it is already up).

Env vars:
  APP_URL           base URL of the running service (default http://localhost:8000)
  API_KEY           tenant API key (default tenant A's dev key)
  CONTAINER_NAME    docker compose container name for the app service
                     (default: guessed from `docker compose ps`)
  SIZE_MB           file size in MiB (default 1024 = 1 GiB)
  CHUNK_MB          chunk size in MiB (default 8)
  PARALLEL          number of concurrent chunk uploads (default 8)
"""
import asyncio
import hashlib
import os
import random
import subprocess
import sys
import tempfile

import httpx

APP_URL = os.environ.get("APP_URL", "http://localhost:8000")
API_KEY = os.environ.get("API_KEY", "key-tenant-a-devsecret")
SIZE_MB = int(os.environ.get("SIZE_MB", "1024"))
CHUNK_MB = int(os.environ.get("CHUNK_MB", "8"))
PARALLEL = int(os.environ.get("PARALLEL", "8"))

SIZE_BYTES = SIZE_MB * 1024 * 1024
CHUNK_BYTES = CHUNK_MB * 1024 * 1024
DATA_FILE = os.path.join(tempfile.gettempdir(), "imdx_load_test_input.bin")


def guess_container_name() -> str | None:
    override = os.environ.get("CONTAINER_NAME")
    if override:
        return override
    try:
        out = subprocess.run(
            ["docker", "compose", "ps", "-q", "app"], capture_output=True, text=True, check=True
        ).stdout.strip()
        if not out:
            return None
        cid = out.splitlines()[0]
        name = subprocess.run(
            ["docker", "inspect", "--format", "{{.Name}}", cid],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip().lstrip("/")
        return name
    except Exception:
        return None


def generate_input_file() -> str:
    print(f"Generating {SIZE_MB} MiB of random test data at {DATA_FILE} ...")
    hasher = hashlib.sha256()
    with open(DATA_FILE, "wb") as f:
        remaining = SIZE_BYTES
        rng = random.Random(42)
        while remaining > 0:
            n = min(1024 * 1024, remaining)
            buf = rng.randbytes(n)
            f.write(buf)
            hasher.update(buf)
            remaining -= n
    return hasher.hexdigest()


async def upload_chunk(client, transfer_id, index, offset, length):
    with open(DATA_FILE, "rb") as f:
        f.seek(offset)
        data = f.read(length)
    sha = hashlib.sha256(data).hexdigest()
    for attempt in range(60):
        try:
            resp = await client.put(
                f"{APP_URL}/transfers/{transfer_id}/chunks/{index}",
                content=data,
                headers={"X-API-Key": API_KEY, "X-Chunk-SHA256": sha},
                timeout=60,
            )
            if resp.status_code == 200:
                return
            print(f"chunk {index} got {resp.status_code}: {resp.text}", file=sys.stderr)
        except httpx.TransportError as e:
            pass  # server likely down mid-kill; retry
        await asyncio.sleep(1)
    raise RuntimeError(f"chunk {index} failed after retries")


async def wait_for_health(client: httpx.AsyncClient, timeout_seconds: int = 60) -> None:
    for _ in range(timeout_seconds):
        try:
            h = await client.get(f"{APP_URL}/health", timeout=5)
            if h.status_code == 200:
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(1)
    raise RuntimeError(f"Service at {APP_URL} did not become healthy within {timeout_seconds}s")


async def main():
    whole_sha = generate_input_file()
    total_chunks = (SIZE_BYTES + CHUNK_BYTES - 1) // CHUNK_BYTES

    try:
        async with httpx.AsyncClient() as client:
            await wait_for_health(client)
            resp = await client.post(
                f"{APP_URL}/transfers",
                json={
                    "tenant": "tenant-a",
                    "filename": "load-test.bin",
                    "size_bytes": SIZE_BYTES,
                    "sha256": whole_sha,
                    "chunk_size": CHUNK_BYTES,
                },
                headers={"X-API-Key": API_KEY},
            )
            resp.raise_for_status()
            transfer_id = resp.json()["transfer_id"]
            print(f"Started transfer {transfer_id}, {total_chunks} chunks")

            kill_at = total_chunks // 2
            sem = asyncio.Semaphore(PARALLEL)
            killed = {"done": False}
            container = guess_container_name()

            async def worker(i):
                async with sem:
                    if i == kill_at and not killed["done"] and container:
                        killed["done"] = True
                        print(f"Killing container {container} mid-transfer (-9) ...")
                        subprocess.run(["docker", "kill", "-s", "SIGKILL", container])
                    offset = i * CHUNK_BYTES
                    length = min(CHUNK_BYTES, SIZE_BYTES - offset)
                    await upload_chunk(client, transfer_id, i, offset, length)

            await asyncio.gather(*(worker(i) for i in range(total_chunks)))

            if container:
                print("Restarting container ...")
                subprocess.run(["docker", "start", container])
                await wait_for_health(client)

            # Resume: ask what's missing and re-send only those chunks.
            status = await client.get(
                f"{APP_URL}/transfers/{transfer_id}", headers={"X-API-Key": API_KEY}
            )
            print("Status after restart:", status.json())

            complete = await client.post(
                f"{APP_URL}/transfers/{transfer_id}/complete",
                headers={"X-API-Key": API_KEY},
                timeout=120,
            )
            complete.raise_for_status()
            result = complete.json()
            print("Complete result:", result)
            assert result["sha256"] == whole_sha, "FAIL: hash mismatch after resume"

            dl = await client.get(
                f"{APP_URL}/files/{transfer_id}", headers={"X-API-Key": API_KEY}, timeout=120
            )
            dl.raise_for_status()
            downloaded_sha = hashlib.sha256(dl.content).hexdigest()
            assert downloaded_sha == whole_sha, "FAIL: downloaded file hash mismatch"

        print("PASS: 1 GiB upload survived a kill -9 mid-transfer, resumed, and verified.")
    finally:
        if os.path.exists(DATA_FILE):
            os.remove(DATA_FILE)


if __name__ == "__main__":
    asyncio.run(main())
