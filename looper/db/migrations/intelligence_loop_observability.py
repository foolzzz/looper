"""Add intelligence loop observability, eval flywheel exports, and routing circuit break tables (migration 2890)."""

from __future__ import annotations

import asyncpg

name = "intelligence_loop_observability"
order = pending_order = 2890

_TABLES = (
    "bot_memory_telemetry_events",
    "eval_flywheel_exports",
    "routing_circuit_breaks",
)

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS bot_memory_telemetry_events (
    event_id        TEXT PRIMARY KEY,
    bot_id          TEXT NOT NULL
                    CHECK (char_length(btrim(bot_id)) BETWEEN 1 AND 96),
    event_kind      TEXT NOT NULL
                    CHECK (event_kind IN (
                        'prompt_inject',
                        'guardrail_event',
                        'false_positive_override',
                        'tidy_run',
                        'tidy_undo'
                    )),
    doc_key         TEXT NOT NULL DEFAULT '',
    tier            TEXT NOT NULL DEFAULT ''
                    CHECK (tier IN ('', 'tier1_soul', 'tier2_hot_memory', 'tier3_topic', 'tier4_archive')),
    session_key     TEXT NULL,
    guardrail_code  TEXT NULL,
    outcome         TEXT NOT NULL DEFAULT 'ok'
                    CHECK (outcome IN ('ok', 'hit', 'miss', 'blocked', 'restored', 'applied', 'skipped', 'undone', 'error')),
    injected_chars  INTEGER NOT NULL DEFAULT 0 CHECK (injected_chars >= 0),
    batch_id        TEXT NULL,
    meta_json       JSONB NOT NULL DEFAULT '{}'::jsonb
                    CHECK (jsonb_typeof(meta_json) = 'object'),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_bot_memory_telemetry_bot_kind_time
    ON bot_memory_telemetry_events (bot_id, event_kind, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_bot_memory_telemetry_kind_time
    ON bot_memory_telemetry_events (event_kind, created_at DESC);

CREATE TABLE IF NOT EXISTS eval_flywheel_exports (
    export_id           TEXT PRIMARY KEY,
    case_id             TEXT NOT NULL UNIQUE
                        CHECK (char_length(btrim(case_id)) BETWEEN 1 AND 64),
    source_kind         TEXT NOT NULL
                        CHECK (source_kind IN ('correction', 'task_rework', 'incident', 'routing_circuit_break')),
    source_ref          TEXT NOT NULL DEFAULT '',
    task_id             TEXT NULL REFERENCES tasks(id) ON DELETE SET NULL,
    target_mode         TEXT NOT NULL DEFAULT 'local_only'
                        CHECK (target_mode IN ('local_only', 'repo_evals')),
    export_path         TEXT NOT NULL DEFAULT '',
    redaction_sha256    TEXT NOT NULL
                        CHECK (char_length(redaction_sha256) = 64),
    ci_gate_status      TEXT NOT NULL DEFAULT 'pending'
                        CHECK (ci_gate_status IN ('pending', 'passed', 'failed')),
    last_smoke_at       TIMESTAMPTZ NULL,
    created_by          TEXT NOT NULL DEFAULT 'operator',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_eval_flywheel_exports_source_time
    ON eval_flywheel_exports (source_kind, created_at DESC);

CREATE TABLE IF NOT EXISTS routing_circuit_breaks (
    break_id                TEXT PRIMARY KEY,
    project_id              TEXT NOT NULL DEFAULT '__global__'
                            CHECK (char_length(btrim(project_id)) BETWEEN 1 AND 128),
    use_id                  TEXT NOT NULL
                            CHECK (char_length(btrim(use_id)) BETWEEN 1 AND 64),
    state                   TEXT NOT NULL DEFAULT 'open'
                            CHECK (state IN ('open', 'half_open', 'closed')),
    from_profile_id         TEXT NOT NULL
                            CHECK (char_length(btrim(from_profile_id)) BETWEEN 1 AND 128),
    fallback_profile_id     TEXT NOT NULL
                            CHECK (char_length(btrim(fallback_profile_id)) BETWEEN 1 AND 128),
    trigger_reason          TEXT NOT NULL
                            CHECK (trigger_reason IN (
                                'retry_rate_regression',
                                'first_pass_drop',
                                'cost_inversion',
                                'manual_trip'
                            )),
    window_days             INTEGER NOT NULL DEFAULT 14 CHECK (window_days BETWEEN 1 AND 90),
    sample_size             INTEGER NOT NULL DEFAULT 0 CHECK (sample_size >= 0),
    routed_retry_rate       DOUBLE PRECISION NULL,
    baseline_retry_rate     DOUBLE PRECISION NULL,
    routed_mean_cost_usd    DOUBLE PRECISION NULL,
    baseline_mean_cost_usd  DOUBLE PRECISION NULL,
    sample_task_ids_json    JSONB NOT NULL DEFAULT '[]'::jsonb
                            CHECK (jsonb_typeof(sample_task_ids_json) = 'array'),
    eval_lead_status        TEXT NOT NULL DEFAULT 'pending'
                            CHECK (eval_lead_status IN ('pending', 'exported', 'dismissed')),
    opened_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    cooldown_until          TIMESTAMPTZ NULL,
    reset_at                TIMESTAMPTZ NULL,
    reset_by                TEXT NULL,
    reset_reason            TEXT NOT NULL DEFAULT '',
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((state = 'closed') = (reset_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_routing_circuit_breaks_scope_state
    ON routing_circuit_breaks (project_id, use_id, state, opened_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS uq_routing_circuit_breaks_active_scope
    ON routing_circuit_breaks (project_id, use_id)
    WHERE state IN ('open', 'half_open');
"""

rollback_ddl = """\
DROP TABLE IF EXISTS routing_circuit_breaks;
DROP TABLE IF EXISTS eval_flywheel_exports;
DROP TABLE IF EXISTS bot_memory_telemetry_events;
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
