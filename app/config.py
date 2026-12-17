import os
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass


class Settings:
    database_url: str = os.environ.get(
        "DATABASE_URL", "postgresql://imdx:imdx@localhost:5432/imdx"
    )
    storage_root: str = os.environ.get("STORAGE_ROOT", "/data")
    link_signing_secret: str = os.environ.get(
        "LINK_SIGNING_SECRET", "dev-only-insecure-secret-change-me"
    )
    # How long (seconds) a transfer may sit untouched before the cleanup job
    # deletes it and releases its reserved quota. Default 1 hour, overridable
    # so tests can use e.g. 10 seconds.
    abandoned_transfer_seconds: int = int(
        os.environ.get("ABANDONED_TRANSFER_SECONDS", "3600")
    )
    cleanup_interval_seconds: int = int(
        os.environ.get("CLEANUP_INTERVAL_SECONDS", "5")
    )
    max_chunk_size: int = 16 * 1024 * 1024
    min_chunk_size: int = 1 * 1024 * 1024
    max_link_ttl_seconds: int = 3600


settings = Settings()
