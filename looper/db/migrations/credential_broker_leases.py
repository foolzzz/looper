"""Add Host Credential Broker lease and audit event tables (migration 2910)."""

from __future__ import annotations

import asyncpg

name = "credential_broker_leases"
order = pending_order = 2910

_TABLES = (
    "credential_broker_leases",
    "credential_broker_audit_events",
)

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS credential_broker_leases (
    lease_id                TEXT PRIMARY KEY,
    token_sha256            TEXT NOT NULL UNIQUE
                            CHECK (char_length(token_sha256) = 64),
    run_id                  TEXT NOT NULL
                            CHECK (char_length(btrim(run_id)) BETWEEN 1 AND 128),
    session_key             TEXT NOT NULL DEFAULT '',
    provider_id             TEXT NOT NULL
                            CHECK (char_length(btrim(provider_id)) BETWEEN 1 AND 128),
    account_id              TEXT NULL,
    runtime_type            TEXT NOT NULL
                            CHECK (char_length(btrim(runtime_type)) BETWEEN 1 AND 64),
    audience                TEXT NOT NULL DEFAULT 'local'
                            CHECK (audience IN ('local', 'sandbox', 'remote_tunnel')),
    host_id                 TEXT NULL,
    allowed_upstream_host   TEXT NOT NULL
                            CHECK (char_length(btrim(allowed_upstream_host)) BETWEEN 1 AND 255),
    state                   TEXT NOT NULL DEFAULT 'active'
                            CHECK (state IN ('active', 'revoked', 'expired')),
    request_count           BIGINT NOT NULL DEFAULT 0 CHECK (request_count >= 0),
    issued_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at            TIMESTAMPTZ NULL,
    expires_at              TIMESTAMPTZ NOT NULL,
    revoked_at              TIMESTAMPTZ NULL,
    revoke_reason           TEXT NOT NULL DEFAULT '',
    CHECK (expires_at > issued_at),
    CHECK ((state = 'revoked') = (revoked_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_credential_broker_leases_run_state
    ON credential_broker_leases (run_id, state);

CREATE INDEX IF NOT EXISTS idx_credential_broker_leases_active_expiry
    ON credential_broker_leases (expires_at ASC)
    WHERE state = 'active';

CREATE TABLE IF NOT EXISTS credential_broker_audit_events (
    event_id        TEXT PRIMARY KEY,
    lease_id        TEXT NULL REFERENCES credential_broker_leases(lease_id) ON DELETE SET NULL,
    run_id          TEXT NOT NULL DEFAULT '',
    provider_id     TEXT NOT NULL DEFAULT '',
    event_kind      TEXT NOT NULL
                    CHECK (event_kind IN (
                        'issued',
                        'renewed',
                        'revoked',
                        'oauth_refreshed',
                        'account_rotated',
                        'rejected_invalid_token',
                        'rejected_expired',
                        'rejected_scope_violation',
                        'rejected_ssrf_blocked'
                    )),
    detail_json     JSONB NOT NULL DEFAULT '{}'::jsonb
                    CHECK (jsonb_typeof(detail_json) = 'object'),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_credential_broker_audit_kind_time
    ON credential_broker_audit_events (event_kind, created_at DESC);
"""

rollback_ddl = """\
DROP TABLE IF EXISTS credential_broker_audit_events;
DROP TABLE IF EXISTS credential_broker_leases;
"""


async def pending(conn: asyncpg.Connection) -> bool:
    for table in _TABLES:
        exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)
        if not exists:
            return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    del sql, state
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    return True
