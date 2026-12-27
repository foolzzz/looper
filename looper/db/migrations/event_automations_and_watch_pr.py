"""Event-driven Automations, --precheck zero-token gating, and watch-pr schema (migration 2850).

Adds ``automations`` and ``automation_runs`` with database-level subject folding
uniqueness (``uq_automation_runs_active_subject``) and active watch-pr uniqueness
(``uq_automations_active_watch_pr``).
"""

from __future__ import annotations

import asyncpg

name = "event_automations_and_watch_pr"
order = pending_order = 2850

_TABLES = ("automations", "automation_runs")

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS automations (
    automation_id        TEXT PRIMARY KEY,
    name                 TEXT NOT NULL CHECK (char_length(btrim(name)) BETWEEN 1 AND 160),
    kind                 TEXT NOT NULL CHECK (kind IN ('cron', 'event', 'watch_pr', 'once')),
    enabled              BOOLEAN NOT NULL DEFAULT true,
    manager_id           TEXT NOT NULL DEFAULT 'manager'
                         REFERENCES managers(id) ON DELETE RESTRICT,
    project_id           TEXT NULL REFERENCES projects(id) ON DELETE SET NULL,

    cron                 TEXT NULL,
    timezone             TEXT NOT NULL DEFAULT 'UTC',
    event_source         TEXT NULL CHECK (event_source IS NULL OR event_source IN (
                             'webhook', 'entity_watch', 'internal_bus', 'work_item'
                         )),
    event_filter_json    JSONB NOT NULL DEFAULT '{}'::jsonb
                         CHECK (jsonb_typeof(event_filter_json) = 'object'),

    precheck_command     TEXT NULL,
    precheck_timeout_sec INTEGER NOT NULL DEFAULT 30 CHECK (precheck_timeout_sec BETWEEN 1 AND 300),
    precheck_work_dir    TEXT NOT NULL DEFAULT '',

    subject_key_template TEXT NOT NULL DEFAULT '',
    once                 BOOLEAN NOT NULL DEFAULT false,
    deadline_at          TIMESTAMPTZ NULL,
    fired_once_at        TIMESTAMPTZ NULL,

    target_session_key   TEXT NULL,
    origin_dispatch_id   TEXT NULL,
    work_item_id         TEXT NULL,
    prompt_template      TEXT NOT NULL DEFAULT '',

    entity_ref           TEXT NULL,
    max_fix_attempts     INTEGER NOT NULL DEFAULT 2 CHECK (max_fix_attempts BETWEEN 1 AND 10),
    fix_attempts_used    INTEGER NOT NULL DEFAULT 0 CHECK (fix_attempts_used >= 0),
    who_can_ask_json     JSONB NOT NULL DEFAULT '[]'::jsonb
                         CHECK (jsonb_typeof(who_can_ask_json) = 'array'),
    owner_gate           BOOLEAN NOT NULL DEFAULT true,

    next_fire_at         TIMESTAMPTZ NULL,
    last_fired_at        TIMESTAMPTZ NULL,
    metadata_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_automations_enabled_next
    ON automations (enabled, next_fire_at ASC)
    WHERE enabled = true AND next_fire_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_automations_once_deadline
    ON automations (deadline_at ASC)
    WHERE enabled = true AND once = true AND fired_once_at IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_automations_active_watch_pr
    ON automations (manager_id, entity_ref)
    WHERE kind = 'watch_pr' AND enabled = true AND entity_ref IS NOT NULL;

CREATE TABLE IF NOT EXISTS automation_runs (
    run_id               TEXT PRIMARY KEY,
    automation_id        TEXT NOT NULL REFERENCES automations(automation_id) ON DELETE CASCADE,
    subject_key          TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL CHECK (status IN (
                             'pending', 'running', 'skipped_precheck',
                             'folded', 'succeeded', 'failed',
                             'circuit_broken', 'denied_sender', 'timed_out'
                         )),
    trigger_reason       TEXT NOT NULL DEFAULT '',
    folded_count         INTEGER NOT NULL DEFAULT 0 CHECK (folded_count >= 0),
    folded_events_json   JSONB NOT NULL DEFAULT '[]'::jsonb
                         CHECK (jsonb_typeof(folded_events_json) = 'array'),
    precheck_exit_code   INTEGER NULL,
    precheck_stdout_tail TEXT NOT NULL DEFAULT '',
    precheck_stderr_tail TEXT NOT NULL DEFAULT '',
    llm_tokens_used      INTEGER NOT NULL DEFAULT 0 CHECK (llm_tokens_used >= 0),
    target_ref           TEXT NOT NULL DEFAULT '',
    error                TEXT NOT NULL DEFAULT '',
    started_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at          TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS idx_automation_runs_aut_time
    ON automation_runs (automation_id, started_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS uq_automation_runs_active_subject
    ON automation_runs (automation_id, subject_key)
    WHERE subject_key <> '' AND status IN ('pending', 'running');
"""

rollback_ddl = """\
DROP TABLE IF EXISTS automation_runs;
DROP TABLE IF EXISTS automations;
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
