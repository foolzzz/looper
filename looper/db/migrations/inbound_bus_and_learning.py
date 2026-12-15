"""Unified InboundEvent Bus & Diff-Gated Self-Learning schema additions (migration 2720).

Adds two tables supporting:
- ``inbound_event_log``: idempotent, deduplicated audit and routing log for
  unified inbound events across channels, webhooks, GitHub, schedules, and
  message streams (including anti-self-loop, bot-allowlist, and human-takeover
  auto-pause decisions);
- ``learning_proposals``: Diff-gated self-learning proposals for Playbooks,
  knowledge notes, and routing rules with ``base_sha256`` drift protection.
"""

from __future__ import annotations

import asyncpg

name = "inbound_bus_and_learning"
order = pending_order = 2720

_INBOUND_EVENT_LOG_DDL = """\
CREATE TABLE IF NOT EXISTS inbound_event_log (
    event_id             TEXT PRIMARY KEY,
    dedupe_key           TEXT UNIQUE NOT NULL,
    source_kind          TEXT NOT NULL
                         CHECK (source_kind IN (
                             'channel',
                             'webhook',
                             'github',
                             'schedule',
                             'message_stream'
                         )),
    source_ref           TEXT NOT NULL DEFAULT '',
    subject_key          TEXT NOT NULL DEFAULT '',
    author_id            TEXT NOT NULL DEFAULT '',
    is_self_bot          BOOLEAN NOT NULL DEFAULT false,
    routed_manager_id    TEXT NULL,
    watch_id             TEXT NULL,
    decision             TEXT NOT NULL
                         CHECK (decision IN (
                             'dispatched',
                             'deduped',
                             'self_loop_ignored',
                             'bot_filtered',
                             'human_takeover_paused',
                             'unmatched'
                         )),
    payload_summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_inbound_event_log_manager_created
    ON inbound_event_log (routed_manager_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_inbound_event_log_subject_created
    ON inbound_event_log (subject_key, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_inbound_event_log_source_decision
    ON inbound_event_log (source_kind, decision, created_at DESC);
"""

_LEARNING_PROPOSALS_DDL = """\
CREATE TABLE IF NOT EXISTS learning_proposals (
    proposal_id      TEXT PRIMARY KEY,
    manager_id       TEXT NOT NULL,
    target_kind      TEXT NOT NULL
                     CHECK (target_kind IN ('playbook', 'knowledge_note', 'routing_rule')),
    target_ref       TEXT NOT NULL,
    title            TEXT NOT NULL,
    rationale        TEXT NOT NULL DEFAULT '',
    base_sha256      TEXT NOT NULL DEFAULT '',
    proposed_diff    TEXT NOT NULL DEFAULT '',
    proposed_content TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'approved', 'rejected', 'applied')),
    reviewer_note    TEXT NOT NULL DEFAULT '',
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_learning_proposals_manager_status
    ON learning_proposals (manager_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_learning_proposals_target
    ON learning_proposals (manager_id, target_kind, target_ref);
"""

_TABLES = (
    "inbound_event_log",
    "learning_proposals",
)

fresh_ddl = _INBOUND_EVENT_LOG_DDL + "\n" + _LEARNING_PROPOSALS_DDL

rollback_ddl = """\
DROP TABLE IF EXISTS learning_proposals;
DROP TABLE IF EXISTS inbound_event_log;
"""


async def _missing_tables(conn: asyncpg.Connection) -> bool:
    for table in _TABLES:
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
    await conn.execute(_INBOUND_EVENT_LOG_DDL)
    await conn.execute(_LEARNING_PROPOSALS_DDL)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name
    )
    return True
