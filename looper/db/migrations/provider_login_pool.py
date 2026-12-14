"""Provider Multi-Account Login Pool (Phase E1) schema additions.

Adds ``provider_pool_accounts``, ``provider_pool_cooldowns`` and
``provider_pool_limit_windows`` for file-isolated multi-account OAuth login
pools, per-(account, quota_group) cooldowns and per-account quota windows.
Existing ``provider_limit_windows`` remains unchanged for backward
compatibility when a provider has no pooled accounts.
"""

from __future__ import annotations

import asyncpg

name = "provider_login_pool"
order = pending_order = 2660

_PROVIDER_POOL_ACCOUNTS_DDL = """\
CREATE TABLE IF NOT EXISTS provider_pool_accounts (
    account_id                TEXT PRIMARY KEY,
    provider_id               TEXT NOT NULL,
    runtime_type              TEXT NOT NULL
                              CHECK (runtime_type IN ('agy', 'claude-code', 'codex', 'grok')),
    label                     TEXT NOT NULL,
    email_hint                TEXT NOT NULL DEFAULT '',
    subject_hash              TEXT NOT NULL DEFAULT '',
    auth_slot                 TEXT NOT NULL DEFAULT 'default'
                              CHECK (auth_slot IN ('default', 'legacy', 'unified')),
    status                    TEXT NOT NULL DEFAULT 'active'
                              CHECK (status IN ('active', 'paused', 'signed_out')),
    priority                  INTEGER NOT NULL DEFAULT 100,
    storage_relpath           TEXT NOT NULL,
    last_used_at              TIMESTAMPTZ NULL,
    last_quota_polled_at      TIMESTAMPTZ NULL,
    last_error                TEXT NOT NULL DEFAULT '',
    created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_provider_pool_accounts_provider
    ON provider_pool_accounts (provider_id, priority ASC, created_at ASC);
"""

_PROVIDER_POOL_COOLDOWNS_DDL = """\
CREATE TABLE IF NOT EXISTS provider_pool_cooldowns (
    account_id                TEXT NOT NULL
                              REFERENCES provider_pool_accounts(account_id) ON DELETE CASCADE,
    quota_group               TEXT NOT NULL
                              CHECK (quota_group IN ('all', 'gemini', '3p')),
    reason                    TEXT NOT NULL DEFAULT 'rate_limit',
    cooldown_until            TIMESTAMPTZ NOT NULL,
    until_known               BOOLEAN NOT NULL DEFAULT false,
    backoff_step              INTEGER NOT NULL DEFAULT 0,
    record_id                 BIGINT NULL,
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (account_id, quota_group)
);
CREATE INDEX IF NOT EXISTS idx_provider_pool_cooldowns_until
    ON provider_pool_cooldowns (cooldown_until);
"""

_PROVIDER_POOL_LIMIT_WINDOWS_DDL = """\
CREATE TABLE IF NOT EXISTS provider_pool_limit_windows (
    account_id                TEXT NOT NULL
                              REFERENCES provider_pool_accounts(account_id) ON DELETE CASCADE,
    provider_id               TEXT NOT NULL,
    quota_group               TEXT NOT NULL DEFAULT 'all'
                              CHECK (quota_group IN ('all', 'gemini', '3p')),
    window_name               TEXT NOT NULL,
    status                    TEXT NOT NULL
                              CHECK (status IN ('allowed', 'warning', 'rejected')),
    utilization               DOUBLE PRECISION NULL,
    resets_at                 TIMESTAMPTZ NULL,
    window_minutes            INTEGER NULL,
    source                    TEXT NOT NULL,
    record_id                 BIGINT NULL,
    observed_at               TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (account_id, window_name)
);
CREATE INDEX IF NOT EXISTS idx_provider_pool_windows_provider
    ON provider_pool_limit_windows (provider_id, account_id);
"""

fresh_ddl = (
    _PROVIDER_POOL_ACCOUNTS_DDL
    + "\n"
    + _PROVIDER_POOL_COOLDOWNS_DDL
    + "\n"
    + _PROVIDER_POOL_LIMIT_WINDOWS_DDL
)

rollback_ddl = """\
DROP TABLE IF EXISTS provider_pool_limit_windows;
DROP TABLE IF EXISTS provider_pool_cooldowns;
DROP TABLE IF EXISTS provider_pool_accounts;
"""


async def _missing_tables(conn: asyncpg.Connection) -> bool:
    for table in (
        "provider_pool_accounts",
        "provider_pool_cooldowns",
        "provider_pool_limit_windows",
    ):
        if not bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)):
            return True
    return False


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name
    ):
        return False
    return await _missing_tables(conn)


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_PROVIDER_POOL_ACCOUNTS_DDL)
    await conn.execute(_PROVIDER_POOL_COOLDOWNS_DDL)
    await conn.execute(_PROVIDER_POOL_LIMIT_WINDOWS_DDL)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name
    )
    return True
