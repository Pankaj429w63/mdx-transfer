-- IMDX transfer service schema

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS tenants (
    id              TEXT PRIMARY KEY,
    api_key         TEXT UNIQUE NOT NULL,
    quota_bytes     BIGINT NOT NULL,
    used_bytes      BIGINT NOT NULL DEFAULT 0,
    reserved_bytes  BIGINT NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS transfers (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       TEXT NOT NULL REFERENCES tenants(id),
    filename        TEXT NOT NULL,
    size_bytes      BIGINT NOT NULL,
    sha256          TEXT NOT NULL,
    chunk_size      INT NOT NULL,
    total_chunks    INT NOT NULL,
    -- uploading -> completed | aborted
    state           TEXT NOT NULL DEFAULT 'uploading',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_activity   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_transfers_tenant ON transfers(tenant_id);
CREATE INDEX IF NOT EXISTS idx_transfers_state_activity ON transfers(state, last_activity);

CREATE TABLE IF NOT EXISTS chunks (
    transfer_id     UUID NOT NULL REFERENCES transfers(id) ON DELETE CASCADE,
    chunk_index     INT NOT NULL,
    size_bytes      INT NOT NULL,
    sha256          TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (transfer_id, chunk_index)
);

CREATE TABLE IF NOT EXISTS files (
    id              UUID PRIMARY KEY, -- same as transfer id, becomes "file id" once completed
    tenant_id       TEXT NOT NULL REFERENCES tenants(id),
    filename        TEXT NOT NULL,
    size_bytes      BIGINT NOT NULL,
    sha256          TEXT NOT NULL,
    path            TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS download_links (
    token           TEXT PRIMARY KEY,
    file_id         UUID NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    expires_at      TIMESTAMPTZ NOT NULL,
    revoked         BOOLEAN NOT NULL DEFAULT false,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
