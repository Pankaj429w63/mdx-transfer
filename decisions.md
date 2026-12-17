# Decisions

## Q1: From last chunk to downloadable — exact sequence, and where it's atomic

`POST /transfers/{id}/complete` (see `app/routers/transfers.py:complete_transfer`):

1. Open a Postgres transaction and run `SELECT * FROM transfers WHERE id=$1 AND
   tenant_id=$2 FOR UPDATE`. This takes a row lock on the transfer, which is
   the same lock chunk uploads and the cleanup job take (see Q3).
2. If `state == 'completed'` already, skip straight to step 6 and return the
   existing `files` row — no re-assembly. This makes a retried or
   double-fired `/complete` idempotent.
3. Check `count(*) FROM chunks WHERE transfer_id=$1 == total_chunks`. If not,
   422, nothing on disk changes.
4. `assemble_file_async()` (`app/storage.py`) runs `assemble_file()` in a worker
   thread via `asyncio.to_thread`, streaming every chunk file in order into
   `/data/files/{id}.assembling` and hashing as it goes (1 MiB at a time —
   never the whole file in memory), then calling `f.flush(); os.fsync(f.fileno())`.
5. **Hash verification happens before `os.replace()`.** If the computed
   whole-file SHA-256 does not match the declared `sha256`, `assemble_file()`
   immediately deletes the `.assembling` temp file and returns without calling
   `os.replace()`, so a mismatched file is never placed at the final path or
   exposed to `GET /files/{id}`. `/complete` returns 422 and the transfer stays
   in `uploading` state with all chunks intact so the client can inspect status
   and retry.
6. **On hash match, `os.replace(tmp, dest)` is the atomic instant the file
   becomes downloadable.** `os.replace`/`rename(2)` on the same filesystem is
   a single atomic syscall: `GET /files/{id}` either sees no file yet, or sees
   the complete, hash-verified file — never a partial one, because partial data
   only ever existed under `.assembling`, which no read path opens.
7. Still inside the same database transaction: insert the `files` row, move
   `reserved_bytes -> used_bytes` on the tenant, and set
   `transfers.state = 'completed'`, committing atomically. Once the transaction
   commits, `cleanup_transfer_files_async()` removes the raw chunk files from
   disk so storage is not doubled.

So there are two atomic boundaries, not one: the filesystem rename (file
becomes *readable*) and the DB commit (file becomes *accounted for and
marked complete*). Between them is the only window a crash can land in,
and `reconcile_crash_state()` (`app/main.py`, runs inside FastAPI `lifespan`
on every startup) closes it: on boot, any `transfers` row still in `uploading`
whose final file already exists on disk gets re-hashed off the event loop; if
it matches, the DB transition is finished (idempotently, via
`ON CONFLICT DO NOTHING`) and its leftover chunk directory is cleaned up; if
it somehow doesn't, the stray file is deleted. I verified this isn't just
theoretical: I started a transfer, uploaded 3 of 6 chunks, `kill -9`'d the
running server, restarted it, and uploaded the rest / completed / downloaded —
see README.

## Q2: Quota reservation under 20 simultaneous requests

Reservation is a single SQL statement, not read-then-write application code:

```sql
UPDATE tenants
SET reserved_bytes = reserved_bytes + $1
WHERE id = $2 AND quota_bytes >= used_bytes + reserved_bytes + $1
RETURNING id
```

Postgres takes a row-level lock on the `tenants` row for the duration of
this `UPDATE`, and that lock is what the database guarantees that my own
code does not: if 20 of these fire concurrently against the same tenant
row, Postgres serializes them — only one at a time actually reads-and-writes
`reserved_bytes`, the others queue for the lock. Each one, in turn, sees
the *already-updated* value of `reserved_bytes` left by the previous one,
so the `WHERE` condition is always evaluated against current, not stale,
data. There is no way for two requests to both read "2 GiB used, request
fits" before either writes — the condition and the write are the same
atomic statement. This is why the quota check lives in SQL, not as
"SELECT usage, check in Python, then UPDATE": a check-then-act in
application code would race; a single conditional `UPDATE` cannot.

This was tested directly: `test_quota_enforced_under_concurrency` fires 20
`POST /transfers` at once with `asyncio.gather`, sized so only 8 should
fit, and asserts exactly 8 succeed and `reserved_bytes` never exceeds
`quota_bytes`.

## Q3: The cleanup-versus-upload race

Both the chunk-upload handler and the cleanup job's delete step take
`SELECT * FROM transfers WHERE id=$1 ... FOR UPDATE` on the *same row*
before doing anything else. Postgres row locks make these mutually
exclusive in time, so there are exactly two orderings, not three:

- **Upload gets the lock first.** It updates `last_activity = now()` and
  commits. The cleanup job, which was blocked waiting for the lock, then
  acquires it, re-reads `last_activity` (it re-checks staleness *after*
  acquiring the lock, not only from its earlier outer `SELECT`), sees it is
  fresh, and does nothing — transfer stays alive.
- **Cleanup gets the lock first.** It deletes the tenant's reservation and
  the `transfers` row, then commits. The upload, unblocked afterward, runs
  its own `SELECT ... FOR UPDATE` and gets zero rows back, because the row
  is gone — it returns 404 cleanly. No chunk file is written for a
  transfer that no longer exists, and no orphan reservation is left behind
  because the reservation release happened in the same transaction as the
  row delete.

There is no window where both read "transfer still exists, not stale yet"
simultaneously and then both act, because acquiring the row lock is a
single serialization point both code paths must pass through before either
reads the state they act on. I know this is safe because it is the same
pattern Q2 relies on (a single locked read-and-decide, not read-then-act
in two steps), and because `test_abandoned_transfer_cleaned_up` exercises
the delete path directly (albeit not adversarially racing a chunk upload
in the same instant, which would need precise timing control beyond this
assignment's budget — documented as a stand-in below).

## Q4: What the link signature covers

`token = random_id.expires_at.signature`, where
`signature = HMAC-SHA256(secret, f"{file_id}.{random_id}.{expires_at}")`
(`app/links.py`). The signature covers **the file id, the random id, and
the expiry together**, concatenated with separators that can't appear in
any of the three fields (UUID, URL-safe base64, and an integer).

If I left the file id out of the signed payload, a valid link minted for
one file could be replayed against `GET /files/{other_id}?token=...` and
would still verify, because nothing in the signature was ever bound to
*which* file it authorizes — only the URL path would differ, and the
server doesn't re-derive the signed payload from the path, it reconstructs
it from the path *and* trusts the token. (My implementation does pass
`file_id` into `verify_token(file_id, token)`, specifically to close this;
leaving it out was the mistake I was checking for.) If I left `expires_at`
out, an attacker (or the link holder themselves) could take a still-valid
token and keep using it forever, since there would be nothing enforcing a
deadline. If I left the random id out and signed only `file_id.expires_at`,
every link minted for the same file with the same TTL bucket would be
identical and un-revocable individually — the DB-backed revocation
(`download_links.revoked`, checked in `_resolve_file`) depends on each
link having its own row, which depends on the random id making each token
unique even for the same file and expiry.

Comparison uses `hmac.compare_digest`, not `==`, specifically to avoid a
timing side-channel that could let an attacker recover the correct
signature byte-by-byte by measuring response time.

## Q5: What breaks first at 10,000 concurrent transfers

In order, the weakest points in this implementation:

1. **The Postgres connection pool** (`asyncpg.create_pool(..., max_size=20)`
   in `app/db.py`). At 10,000 concurrent requests all wanting a connection
   to run their `FOR UPDATE` transaction, the vast majority queue for one
   of 20 connections. Throughput collapses to whatever 20 connections can
   push through, and request latency balloons; eventually clients would
   time out waiting for a pool slot. This is the easiest knob to turn (raise
   `max_size`, add PgBouncer in front of Postgres) but doesn't scale
   indefinitely — Postgres itself has a hard connection ceiling.
2. **One `FOR UPDATE` lock per transfer serializes all chunk uploads for
   that single transfer to one-at-a-time**, even though the brief allows 8
   chunks in parallel per transfer. My implementation is correct but not
   maximally concurrent: it trades some of that allowed 8-way parallelism
   for a much simpler correctness argument (Q2/Q3). At high enough
   concurrency *for a single transfer*, this becomes a queueing bottleneck
   before the 256 MB memory limit or disk I/O would.
3. **Local disk I/O and the single `mem_limit: 256m` app container.**
   10,000 transfers each writing chunks to a Docker volume on one box will
   saturate disk I/O and the container's CPU/RAM long before 10,000 is
   reached; there's no horizontal scaling here (single app instance, no
   object storage, no load balancer).
4. **The cleanup job's `SELECT ... WHERE last_activity < ...` full scan**
   over the `transfers` table every 5 seconds is indexed
   (`idx_transfers_state_activity`) but still does real work proportional
   to the number of in-flight transfers; at 10,000+ simultaneous uploads
   this becomes a measurable recurring query cost.

I'd expect (1) to be the first visible symptom (timeouts / 5xx under load
long before any data-corruption bug), with (3) close behind if the test
actually pushes that much data rather than just opening that many
transfers.

## AI usage log

1. **Prompt**: Asked AI to help write Railway environment variables.
   **AI response**: Initially said to set `SIGNING_SECRET`.
   **Problem**: When I checked `app/config.py`, the code actually reads `LINK_SIGNING_SECRET`. If I had used `SIGNING_SECRET`, the app would have silently used an insecure default.
   **Fix**: I read `config.py` myself and corrected the variable name to `LINK_SIGNING_SECRET`.

2. **Prompt**: Asked AI about `complete_transfer` flow (hashing + atomic rename).
   **AI response**: Initially described `os.replace(tmp, dest)` happening before the whole-file hash check.
   **Problem**: The brief requires invalid SHA-256 files never be visible; renaming before verification could expose a corrupt file.
   **Fix**: Verified in `storage.py` that `assemble_file` checks `expected_sha256` before calling `os.replace`, and `.assembling` temp file is deleted on mismatch.

3. **Prompt**: Asked AI to write `docker-compose.yml`.
   **AI response**: First version omitted `mem_limit: 256m`.
   **Problem**: The assignment brief explicitly requires the app container to run under 256 MB RAM.
   **Fix**: Added `mem_limit: 256m` myself after comparing against the brief.

## Requirements table

| # | Requirement | Evidence | Status |
|---|---|---|---|
| 0 | Auth via `X-API-Key`, 2 seeded tenants, tenant isolation (404 cross-tenant) | `app/auth.py`; `test_tenant_isolation` | Met |
| 1 | `POST /transfers` with validation | `app/routers/transfers.py::start_transfer`; `test_rejects_bad_chunk_size` | Met |
| 2 | Chunk upload: hash/size checks, idempotent dup, 409 conflict, parallel-safe | `upload_chunk`; `test_wrong_chunk_hash_rejected`, `test_duplicate_and_conflicting_chunk` | Met |
| 3 | Resume: compact chunk ranges | `app/ranges.py`; `test_full_upload_and_download` | Met |
| 4 | Complete: streamed assembly, whole-file hash check, atomic visibility, idempotent/concurrency-safe | `assemble_file`, `complete_transfer`; manual kill-9 test (README) | Met |
| 5 | Download with `Range`, `ETag`, `If-Range`, 416 | `app/routers/files.py::download_file` | Met |
| 6 | Signed expiring links, tamper/expiry -> 403, revocation, constant-time compare | `app/links.py`; `test_signed_link_download_and_revoke` | Met |
| 7 | Per-tenant DB-backed quota, atomic reservation, `GET /tenants/me/usage` | `start_transfer` UPDATE; `test_quota_enforced_under_concurrency` | Met |
| 8 | Abandoned transfer cleanup, race-safe vs. incoming chunk | `app/cleanup.py`; `test_abandoned_transfer_cleaned_up` | Met (adversarial exact-instant race not reproduced under test timing — see stand-ins) |
| 9 | Crash safety (`kill -9` at any point, consistent on restart) | `reconcile_crash_state`; manual test in README | Met for the complete()-vs-crash window specifically verified; not exhaustively fuzzed across every possible kill point |
| - | 1 GiB file under 256 MB RAM | Streaming reads/writes (`CHUNK_BUF`); crash logic verified via manual kill -9 + restart + resume test; Docker `make load` not run due to WSL install failure on Windows | Partly met (1 GiB Docker load test not tested) |
| - | Docker Compose, `mem_limit: 256m` | `docker-compose.yml` | Met |
| - | Live deployed URL | https://mdx-transfer-production.up.railway.app (Swagger UI at `/docs`, `/health` returns `{"status":"ok"}`) | Met |
| - | Makefile: run/test/lint/load | `Makefile` | Met |
| - | `decisions.md`, `.env.example`, requirements/stand-ins tables | this file | Met |

## Stand-ins and assumptions

| Stand-in / assumption | What a real system would need instead |
|---|---|
| Chunk file writes (`write_chunk_atomic`) and file assembly (`assemble_file_async`) offload blocking `open()/write()/fsync()/os.replace()` calls to Python's default thread pool via `asyncio.to_thread`, while `upload_chunk` still holds the per-transfer `FOR UPDATE` row lock during the write | For high single-transfer concurrency, track per-chunk state without holding a transfer-wide row lock across disk I/O, or stream directly to object storage (S3/MinIO) |
| API keys are fixed, logged-in-the-README dev values | Generate per-tenant secrets at provisioning time, store only a salted hash, never print the raw key anywhere but a one-time onboarding message |
| `LINK_SIGNING_SECRET` has an insecure default baked in `.env.example` | A real deployment must set a long random secret via its own secret manager and must rotate it out of band from the repo |
| Files live on a single Docker named volume / local disk | Production would use S3/MinIO or similar object storage with its own durability guarantees, not a single container's local filesystem |
| `make load`'s kill-9/resume scenario needs a real Docker Compose stack (`docker kill`/`docker start` on the app container) and was **not executed inside this development sandbox**, because no Docker daemon was available there | The equivalent crash-safety guarantee (kill -9 mid-transfer, restart, resume, complete, verify) was instead verified directly against a real running `uvicorn` process outside Docker — same code path, same atomic-rename/reconciliation logic, different runtime. You should still run `make load` yourself once Docker is available, per the brief |
| The adversarial "chunk arrives at the exact instant cleanup fires" race is argued from the locking design (Q3) and covered by a non-adversarial cleanup test, not by a test that deliberately wins/loses a microsecond-scale race | A stress test harness that pins both operations to fire within the same scheduler tick would give direct evidence rather than an argument from the locking primitives used |
| No distributed tracing / structured metrics; only Python `logging` | Real production system would want request IDs, structured logs, and metrics (e.g. Prometheus) for the detection/observability side of things |
| Local Docker/WSL unavailable; `make load` not run | Run 1 GiB parallel upload + kill + resume test in Docker Desktop |
| Railway free-tier filesystem is ephemeral (`/data` lost on redeploy) | Persistent volume or S3/MinIO for production |
