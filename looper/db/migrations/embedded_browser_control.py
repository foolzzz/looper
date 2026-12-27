"""Add embedded browser control plane, telemetry, intercept, and verification tables (migration 2875)."""

from __future__ import annotations

import asyncpg

name = "embedded_browser_control"
order = pending_order = 2875

_TABLES = (
    "embedded_browser_tabs",
    "browser_console_entries",
    "browser_network_entries",
    "browser_intercept_rules",
    "browser_verification_runs",
)

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS embedded_browser_tabs (
    tab_id             TEXT PRIMARY KEY,
    worktree_key       TEXT NOT NULL CHECK (char_length(btrim(worktree_key)) BETWEEN 1 AND 256),
    session_key        TEXT NULL,
    task_id            TEXT NULL REFERENCES tasks(id) ON DELETE SET NULL,
    profile_id         TEXT NOT NULL DEFAULT 'default'
                       CHECK (char_length(btrim(profile_id)) BETWEEN 1 AND 64),
    partition_name     TEXT NOT NULL
                       CHECK (partition_name LIKE 'persist:looper-browser-%'),
    backend_kind       TEXT NOT NULL DEFAULT 'playwright'
                       CHECK (backend_kind IN ('electron_view', 'playwright')),
    current_url        TEXT NOT NULL DEFAULT 'about:blank',
    page_title         TEXT NOT NULL DEFAULT '',
    state              TEXT NOT NULL DEFAULT 'open'
                       CHECK (state IN ('open', 'closed')),
    human_control      BOOLEAN NOT NULL DEFAULT false,
    last_snapshot_url  TEXT NULL,
    last_snapshot_at   TIMESTAMPTZ NULL,
    created_by         TEXT NOT NULL DEFAULT 'operator',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at          TIMESTAMPTZ NULL,
    CHECK ((state = 'closed') = (closed_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_embedded_browser_tabs_worktree_state
    ON embedded_browser_tabs (worktree_key, state, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_embedded_browser_tabs_session
    ON embedded_browser_tabs (session_key)
    WHERE session_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS browser_console_entries (
    entry_id           TEXT PRIMARY KEY,
    tab_id             TEXT NOT NULL REFERENCES embedded_browser_tabs(tab_id) ON DELETE CASCADE,
    seq                INTEGER NOT NULL CHECK (seq >= 1),
    level              TEXT NOT NULL
                       CHECK (level IN ('debug', 'log', 'info', 'warn', 'error', 'pageerror')),
    message_text       TEXT NOT NULL,
    source_url         TEXT NOT NULL DEFAULT '',
    line_number        INTEGER NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tab_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_browser_console_entries_tab_level
    ON browser_console_entries (tab_id, level, seq DESC);

CREATE TABLE IF NOT EXISTS browser_network_entries (
    entry_id           TEXT PRIMARY KEY,
    tab_id             TEXT NOT NULL REFERENCES embedded_browser_tabs(tab_id) ON DELETE CASCADE,
    seq                INTEGER NOT NULL CHECK (seq >= 1),
    method             TEXT NOT NULL CHECK (char_length(btrim(method)) BETWEEN 1 AND 16),
    url                TEXT NOT NULL,
    resource_type      TEXT NOT NULL DEFAULT 'fetch',
    status_code        INTEGER NULL CHECK (status_code IS NULL OR status_code BETWEEN 100 AND 599),
    duration_ms        INTEGER NULL CHECK (duration_ms IS NULL OR duration_ms >= 0),
    error_text         TEXT NOT NULL DEFAULT '',
    response_mime      TEXT NOT NULL DEFAULT '',
    body_preview       TEXT NOT NULL DEFAULT '',
    intercepted_by     TEXT NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tab_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_browser_network_entries_tab_status
    ON browser_network_entries (tab_id, status_code, seq DESC);

CREATE TABLE IF NOT EXISTS browser_intercept_rules (
    rule_id            TEXT PRIMARY KEY,
    tab_id             TEXT NOT NULL REFERENCES embedded_browser_tabs(tab_id) ON DELETE CASCADE,
    url_pattern        TEXT NOT NULL CHECK (char_length(btrim(url_pattern)) BETWEEN 1 AND 512),
    method_filter      TEXT NULL CHECK (method_filter IS NULL OR char_length(btrim(method_filter)) BETWEEN 1 AND 16),
    action             TEXT NOT NULL CHECK (action IN ('mock', 'block', 'delay')),
    status_code        INTEGER NULL CHECK (status_code IS NULL OR status_code BETWEEN 100 AND 599),
    content_type       TEXT NOT NULL DEFAULT 'application/json',
    response_body      TEXT NOT NULL DEFAULT '',
    delay_ms           INTEGER NULL CHECK (delay_ms IS NULL OR delay_ms BETWEEN 1 AND 10000),
    enabled            BOOLEAN NOT NULL DEFAULT true,
    hit_count          INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT browser_intercept_rules_action_payload_check
        CHECK (
            (action = 'mock' AND status_code IS NOT NULL)
            OR (action = 'block')
            OR (action = 'delay' AND delay_ms IS NOT NULL)
        )
);

CREATE INDEX IF NOT EXISTS idx_browser_intercept_rules_tab_enabled
    ON browser_intercept_rules (tab_id, enabled);

CREATE TABLE IF NOT EXISTS browser_verification_runs (
    run_id             TEXT PRIMARY KEY,
    tab_id             TEXT NOT NULL REFERENCES embedded_browser_tabs(tab_id) ON DELETE CASCADE,
    worktree_key       TEXT NOT NULL,
    task_id            TEXT NULL REFERENCES tasks(id) ON DELETE SET NULL,
    target_url         TEXT NOT NULL,
    final_url          TEXT NOT NULL DEFAULT '',
    verdict            TEXT NOT NULL CHECK (verdict IN ('pass', 'fail', 'error')),
    console_error_cnt  INTEGER NOT NULL DEFAULT 0 CHECK (console_error_cnt >= 0),
    network_error_cnt  INTEGER NOT NULL DEFAULT 0 CHECK (network_error_cnt >= 0),
    expect_no_console  BOOLEAN NOT NULL DEFAULT true,
    expect_no_5xx      BOOLEAN NOT NULL DEFAULT true,
    evidence_dir       TEXT NOT NULL DEFAULT '',
    screenshot_path    TEXT NOT NULL DEFAULT '',
    summary_json       JSONB NOT NULL DEFAULT '{}'::jsonb
                       CHECK (jsonb_typeof(summary_json) = 'object'),
    duration_ms        INTEGER NULL CHECK (duration_ms IS NULL OR duration_ms >= 0),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_browser_verification_runs_worktree_time
    ON browser_verification_runs (worktree_key, created_at DESC);
"""

rollback_ddl = """\
DROP TABLE IF EXISTS browser_verification_runs;
DROP TABLE IF EXISTS browser_intercept_rules;
DROP TABLE IF EXISTS browser_network_entries;
DROP TABLE IF EXISTS browser_console_entries;
DROP TABLE IF EXISTS embedded_browser_tabs;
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
