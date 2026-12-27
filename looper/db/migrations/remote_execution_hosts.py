"""Add remote execution hosts, instance leases, and reap audit tables (migration 2920)."""

from __future__ import annotations

import asyncpg

name = "remote_execution_hosts"
order = pending_order = 2920

_TABLES = (
    "execution_hosts",
    "workspace_env_instance_leases",
    "workspace_env_reap_audit",
)

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS execution_hosts (
    host_id                 TEXT PRIMARY KEY,
    name                    TEXT NOT NULL UNIQUE
                            CHECK (char_length(btrim(name)) BETWEEN 1 AND 64),
    host_kind               TEXT NOT NULL
                            CHECK (host_kind IN ('local', 'ssh_devbox', 'container_runner', 'recipe')),
    ssh_host                TEXT NOT NULL DEFAULT '',
    remote_workdir          TEXT NOT NULL DEFAULT '',
    container_image         TEXT NOT NULL DEFAULT '',
    recipe_config_json      JSONB NOT NULL DEFAULT '{}'::jsonb
                            CHECK (jsonb_typeof(recipe_config_json) = 'object'),
    broker_tunnel_required  BOOLEAN NOT NULL DEFAULT true,
    max_concurrent_runs     INTEGER NOT NULL DEFAULT 4 CHECK (max_concurrent_runs BETWEEN 1 AND 64),
    enabled                 BOOLEAN NOT NULL DEFAULT true,
    last_doctor_status      TEXT NOT NULL DEFAULT 'unknown'
                            CHECK (last_doctor_status IN ('unknown', 'pass', 'warn', 'fail')),
    last_doctor_at          TIMESTAMPTZ NULL,
    last_doctor_json        JSONB NOT NULL DEFAULT '{}'::jsonb
                            CHECK (jsonb_typeof(last_doctor_json) = 'object'),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS workspace_env_instance_leases (
    instance_id             TEXT PRIMARY KEY
                            REFERENCES workspace_env_instances(instance_id) ON DELETE CASCADE,
    host_id                 TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    owner_run_id            TEXT NULL,
    broker_lease_id         TEXT NULL,
    heartbeat_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    lease_expires_at        TIMESTAMPTZ NOT NULL,
    auto_reap_on_failure    BOOLEAN NOT NULL DEFAULT true,
    reap_attempts           INTEGER NOT NULL DEFAULT 0 CHECK (reap_attempts >= 0),
    last_reap_attempt_at    TIMESTAMPTZ NULL,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_workspace_env_leases_expiry
    ON workspace_env_instance_leases (lease_expires_at ASC);

CREATE TABLE IF NOT EXISTS workspace_env_reap_audit (
    audit_id        TEXT PRIMARY KEY,
    instance_id     TEXT NOT NULL
                    CHECK (char_length(btrim(instance_id)) BETWEEN 1 AND 64),
    host_id         TEXT NULL,
    trigger_reason  TEXT NOT NULL
                    CHECK (trigger_reason IN (
                        'task_finished',
                        'setup_failed_auto_cleanup',
                        'lease_expired_orphan',
                        'operator_manual',
                        'startup_reconcile'
                    )),
    outcome         TEXT NOT NULL
                    CHECK (outcome IN ('destroyed', 'failed', 'already_gone')),
    duration_ms     INTEGER NOT NULL DEFAULT 0 CHECK (duration_ms >= 0),
    error_summary   TEXT NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_workspace_env_reap_audit_instance_time
    ON workspace_env_reap_audit (instance_id, created_at DESC);
"""

rollback_ddl = """\
DROP TABLE IF EXISTS workspace_env_reap_audit;
DROP TABLE IF EXISTS workspace_env_instance_leases;
DROP TABLE IF EXISTS execution_hosts;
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
