import hashlib
import os
import re
import shutil
import tempfile
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

DEFAULT_TEST_DB_URL = "postgresql://imdx:imdx@localhost:5432/imdx_test"
TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DB_URL)

# Override DATABASE_URL before importing app.main so Settings picks up the isolated test DB.
os.environ["DATABASE_URL"] = TEST_DB_URL
os.environ.setdefault(
    "STORAGE_ROOT", os.path.join(tempfile.gettempdir(), "imdx-test-data")
)
os.environ.setdefault("ABANDONED_TRANSFER_SECONDS", "2")
os.environ.setdefault("CLEANUP_INTERVAL_SECONDS", "1")

from app.main import app  # noqa: E402

TENANT_A_KEY = "key-tenant-a-devsecret"
TENANT_B_KEY = "key-tenant-b-devsecret"


def _ensure_safe_test_db_name(db_url: str) -> str:
    db_name = urlsplit(db_url).path.lstrip("/")
    if not re.fullmatch(r"[a-zA-Z0-9_]+", db_name) or not db_name.endswith("_test"):
        raise RuntimeError(
            f"Refusing to wipe non-test database {db_name!r}; "
            "TEST_DATABASE_URL database name must end with '_test'."
        )
    return db_name


async def _ensure_test_database_exists(db_url: str, db_name: str) -> None:
    parsed = urlsplit(db_url)
    admin_url = urlunsplit(parsed._replace(path="/postgres"))
    admin_conn = await asyncpg.connect(admin_url)
    try:
        exists = await admin_conn.fetchval(
            "SELECT 1 FROM pg_database WHERE datname = $1", db_name
        )
        if not exists:
            await admin_conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await admin_conn.close()


@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
async def _fresh_db():
    db_name = _ensure_safe_test_db_name(TEST_DB_URL)
    await _ensure_test_database_exists(TEST_DB_URL, db_name)

    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    finally:
        await conn.close()

    shutil.rmtree(os.environ["STORAGE_ROOT"], ignore_errors=True)

    async with app.router.lifespan_context(app):
        yield


@pytest_asyncio.fixture(loop_scope="session")
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
