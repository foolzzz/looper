"""Add browser_tab_annotations table for page element annotations (migration 2880)."""

from __future__ import annotations

import asyncpg

name = "browser_tab_annotations"
order = pending_order = 2880

_TABLES = ("browser_tab_annotations",)

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS browser_tab_annotations (
    annotation_id          TEXT PRIMARY KEY,
    tab_id                 TEXT NOT NULL CHECK (char_length(btrim(tab_id)) BETWEEN 1 AND 64),
    worktree_key           TEXT NOT NULL CHECK (char_length(btrim(worktree_key)) BETWEEN 1 AND 256),
    session_key            TEXT NULL,
    selection_mode         TEXT NOT NULL DEFAULT 'element'
                           CHECK (selection_mode IN ('element', 'region')),
    page_url               TEXT NOT NULL,
    page_title             TEXT NOT NULL DEFAULT '',
    css_selector           TEXT NOT NULL DEFAULT '',
    ax_role                TEXT NOT NULL DEFAULT '',
    ax_name                TEXT NOT NULL DEFAULT '',
    snapshot_ref           TEXT NULL,
    element_text_excerpt   TEXT NOT NULL DEFAULT '',
    viewport_rect_json     JSONB NOT NULL DEFAULT '{}'::jsonb
                           CHECK (jsonb_typeof(viewport_rect_json) = 'object'),
    crop_screenshot_path   TEXT NOT NULL DEFAULT '',
    severity               TEXT NOT NULL DEFAULT 'ux'
                           CHECK (severity IN ('bug', 'ux', 'copy', 'question')),
    comment_text           TEXT NOT NULL CHECK (char_length(btrim(comment_text)) BETWEEN 1 AND 2000),
    status                 TEXT NOT NULL DEFAULT 'open'
                           CHECK (status IN ('open', 'consumed', 'dismissed')),
    created_by             TEXT NOT NULL DEFAULT 'operator',
    consumed_by_session    TEXT NULL,
    consumed_by_dispatch   TEXT NULL,
    consumed_at            TIMESTAMPTZ NULL,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((status = 'consumed') = (consumed_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_browser_tab_annotations_worktree_status
    ON browser_tab_annotations (worktree_key, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_browser_tab_annotations_tab_status
    ON browser_tab_annotations (tab_id, status, created_at DESC);
"""

rollback_ddl = """\
DROP TABLE IF EXISTS browser_tab_annotations;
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
