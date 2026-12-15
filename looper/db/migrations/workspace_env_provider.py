"""Workspace lifecycle hooks and remote environment provider (Phase E5) schema additions.

Adds ``project_workspace_envs`` for per-project opt-in worktree hooks and
environment provider configuration, and ``workspace_env_instances`` as a
write-ahead ledger tracking provisioned local/SSH/recipe environments so
remote resources cannot leak silently on crash or timeout.
"""

from __future__ import annotations

import asyncpg

name = "workspace_env_provider"
order = pending_order = 2690

_PROJECT_WORKSPACE_ENVS_DDL = """\
CREATE TABLE IF NOT EXISTS project_workspace_envs (
    project_id           TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    hooks_enabled        BOOLEAN NOT NULL DEFAULT false,
    copy_files           JSONB NOT NULL DEFAULT '[]'::jsonb,
    setup_command        TEXT NOT NULL DEFAULT '',
    teardown_command     TEXT NOT NULL DEFAULT '',
    hook_timeout_seconds INTEGER NOT NULL DEFAULT 120,
    provider_kind        TEXT NOT NULL DEFAULT 'local'
                         CHECK (provider_kind IN ('local', 'ssh_devbox', 'recipe')),
    ssh_host             TEXT NOT NULL DEFAULT '',
    remote_workdir       TEXT NOT NULL DEFAULT '',
    create_command       TEXT NOT NULL DEFAULT '',
    resume_command       TEXT NOT NULL DEFAULT '',
    suspend_command      TEXT NOT NULL DEFAULT '',
    destroy_command      TEXT NOT NULL DEFAULT '',
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

_WORKSPACE_ENV_INSTANCES_DDL = """\
CREATE TABLE IF NOT EXISTS workspace_env_instances (
    instance_id          TEXT PRIMARY KEY,
    project_id           TEXT NOT NULL,
    task_id              TEXT NULL,
    provider_kind        TEXT NOT NULL
                         CHECK (provider_kind IN ('local', 'ssh_devbox', 'recipe')),
    state                TEXT NOT NULL
                         CHECK (state IN ('provisioning', 'ready', 'suspended', 'destroying', 'destroyed', 'failed')),
    endpoint_meta        JSONB NOT NULL DEFAULT '{}'::jsonb,
    last_error           TEXT NOT NULL DEFAULT '',
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_workspace_env_instances_project
    ON workspace_env_instances (project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_workspace_env_instances_task
    ON workspace_env_instances (task_id) WHERE task_id IS NOT NULL;
"""

fresh_ddl = _PROJECT_WORKSPACE_ENVS_DDL + "\n" + _WORKSPACE_ENV_INSTANCES_DDL

rollback_ddl = """\
DROP TABLE IF EXISTS workspace_env_instances;
DROP TABLE IF EXISTS project_workspace_envs;
"""


async def _missing_tables(conn: asyncpg.Connection) -> bool:
    for table in ("project_workspace_envs", "workspace_env_instances"):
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
    await conn.execute(_PROJECT_WORKSPACE_ENVS_DDL)
    await conn.execute(_WORKSPACE_ENV_INSTANCES_DDL)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name
    )
    return True
