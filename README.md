# IMDX Transfer Service

A chunked, resumable file-upload/download HTTP service for the Tecmotiv
internship Track 1 assignment. Built with FastAPI, Postgres, and the
filesystem for storage.

## Run it

All commands below assume you are inside the inner project folder (where `docker-compose.yml` lives):

```powershell
cd imdx-transfer   # skip if you are already in the folder with docker-compose.yml
```

### Option A: Docker Compose (recommended)

**Linux / macOS / Git Bash:**
```bash
cp .env.example .env     # optional; defaults work out of the box
make run
```

**Windows 11 (PowerShell):**
```powershell
Copy-Item .env.example .env   # optional; defaults work out of the box
.\scripts\dev.ps1 run
# or directly without the helper script:
docker compose up --build
```

This starts PostgreSQL 16 and the FastAPI app via Docker Compose (`app` container is limited to 256 MB of RAM). The API is available at `http://localhost:8000` (health check: `GET /health`).

Tables are created automatically on startup from `migrations/001_init.sql`.

### Option B: Run the API locally (with Docker only for PostgreSQL, or local PostgreSQL)

```powershell
python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
docker compose up -d --wait db
.\scripts\dev.ps1 local
# or: python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## Seeded tenants (dev/test keys — not real secrets)

| Tenant | API key | Quota |
|---|---|---|
| tenant-a | `key-tenant-a-devsecret` | 2 GiB |
| tenant-b | `key-tenant-b-devsecret` | 5 GiB |

Every request (except a signed download link) must carry:
`X-API-Key: key-tenant-a-devsecret`

## API summary

| Method & path | Purpose |
|---|---|
| `POST /transfers` | Start a transfer: `{tenant, filename, size_bytes, sha256, chunk_size}` |
| `PUT /transfers/{id}/chunks/{n}` | Upload one chunk (raw bytes body, `X-Chunk-SHA256` header) |
| `GET /transfers/{id}` | Status + which chunks are received, as compact ranges |
| `POST /transfers/{id}/complete` | Assemble + verify whole-file hash; file becomes downloadable |
| `GET /files/{id}` | Download, with HTTP `Range` support |
| `POST /files/{id}/links` | Create a signed, expiring download URL (`{ttl_seconds}`) |
| `DELETE /files/{id}/links` | Revoke all active links for a file |
| `GET /tenants/me/usage` | `{quota_bytes, used_bytes, reserved_bytes}` for the calling tenant |

## Try it with curl

```bash
KEY=key-tenant-a-devsecret
SHA=$(sha256sum myfile.bin | cut -d' ' -f1)
SIZE=$(stat -c%s myfile.bin)

# 1. start
curl -s -X POST localhost:8000/transfers -H "X-API-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d "{\"tenant\":\"tenant-a\",\"filename\":\"myfile.bin\",\"size_bytes\":$SIZE,\"sha256\":\"$SHA\",\"chunk_size\":1048576}"
# -> {"transfer_id": "...", "total_chunks": N}

# 2. upload each chunk (example for chunk 0, repeat per chunk)
dd if=myfile.bin bs=1048576 skip=0 count=1 2>/dev/null > /tmp/c0
CSHA=$(sha256sum /tmp/c0 | cut -d' ' -f1)
curl -s -X PUT "localhost:8000/transfers/<id>/chunks/0" \
  -H "X-API-Key: $KEY" -H "X-Chunk-SHA256: $CSHA" --data-binary @/tmp/c0

# 3. check status / resume
curl -s localhost:8000/transfers/<id> -H "X-API-Key: $KEY"

# 4. complete
curl -s -X POST localhost:8000/transfers/<id>/complete -H "X-API-Key: $KEY"

# 5. download
curl -s localhost:8000/files/<id> -H "X-API-Key: $KEY" -o out.bin
```

## Tests & Linting

Automated tests use an isolated database (`TEST_DATABASE_URL`, defaulting to `postgresql://imdx:imdx@localhost:5432/imdx_test`) and refuse to reset any database whose name does not end with `_test`, so your main `imdx` development database is never wiped.

**Linux / macOS (`make`):**
```bash
pip install -r requirements-dev.txt
make test   # starts Postgres in Docker, runs pytest against imdx_test
make load   # 1 GiB upload with parallel chunks, kills the app container
            # mid-transfer, resumes, verifies the hash (needs Docker running)
make lint   # ruff check
make down   # stop containers and remove volumes
```

**Windows 11 (PowerShell, when `make` is not installed):**
```powershell
python -m pip install -r requirements-dev.txt
.\scripts\dev.ps1 test   # starts db and runs: python -m pytest tests/ -v
.\scripts\dev.ps1 load   # builds/starts stack and runs: python scripts/load_test.py
.\scripts\dev.ps1 lint   # runs: python -m ruff check app tests scripts
.\scripts\dev.ps1 down   # runs: docker compose down -v
```

Or run the underlying commands directly in PowerShell:
```powershell
docker compose up -d --wait db
python -m pytest tests/ -v
python -m ruff check app tests scripts
```

The automated suite covers: auth/tenant isolation, chunk hash/size
validation, duplicate vs. conflicting chunk uploads, resumable status
ranges, idempotent `/complete`, HTTP Range downloads, quota enforcement
under 20 concurrent transfer starts, the abandoned-transfer cleanup race,
and signed-link creation/tampering/revocation.

The crash-safety requirement (`kill -9` mid-transfer, then restart) was
additionally verified by hand against a real running process, not only
inside the test suite: a transfer was started, 3 of 6 chunks uploaded, the
server process was killed with `kill -9`, restarted, and the remaining
chunks + `/complete` + download were run successfully with a byte-identical,
hash-matching result. See `decisions.md` Q1/Q3 for how this is guaranteed
rather than just observed once.

## Environment variables

See `.env.example` for the full list with descriptions.

## Known limitations / stand-ins

See the **Stand-ins and assumptions** table in `decisions.md`. The short
version: blocking disk I/O (`write_chunk_atomic`, `assemble_file_async`,
and cleanup) is offloaded via `asyncio.to_thread`, though `upload_chunk`
still holds a per-transfer `FOR UPDATE` row lock during the write;
the `make load` 1 GiB/kill-9 test needs Docker and was not re-run inside
the original container because no Docker daemon was available there (it was
instead verified directly against a running `uvicorn` process — see above).
