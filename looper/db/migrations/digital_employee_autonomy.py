"""Digital Employee Core Engine schema additions (migration 2710).

Adds five tables supporting structured on-demand Playbooks, Manager-owned
schedule/webhook trigger bindings, durable EntityWatch state machines, L0-L3
trust graduation policies, and bounded working-scratchpad entries with tidy-up
undo support.
"""

from __future__ import annotations

import asyncpg

name = "digital_employee_autonomy"
order = pending_order = 2710

_MANAGER_PLAYBOOKS_DDL = """\
CREATE TABLE IF NOT EXISTS manager_playbooks (
    playbook_id           TEXT PRIMARY KEY,
    manager_id            TEXT NOT NULL,
    slug                  TEXT NOT NULL,
    title                 TEXT NOT NULL,
    trigger_keywords_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    sop_markdown          TEXT NOT NULL DEFAULT '',
    required_tools_json   JSONB NOT NULL DEFAULT '[]'::jsonb,
    stakes_level          TEXT NOT NULL DEFAULT 'medium'
                          CHECK (stakes_level IN ('low', 'medium', 'high', 'critical')),
    enabled               BOOLEAN NOT NULL DEFAULT true,
    version               INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (manager_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_manager_playbooks_manager_enabled
    ON manager_playbooks (manager_id, enabled, slug);
"""

_MANAGER_OWNED_TRIGGERS_DDL = """\
CREATE TABLE IF NOT EXISTS manager_owned_triggers (
    binding_id   TEXT PRIMARY KEY,
    manager_id   TEXT NOT NULL,
    trigger_kind TEXT NOT NULL
                 CHECK (trigger_kind IN ('schedule', 'webhook')),
    trigger_id   TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (trigger_kind, trigger_id)
);
CREATE INDEX IF NOT EXISTS idx_manager_owned_triggers_manager
    ON manager_owned_triggers (manager_id, trigger_kind);
"""

_ENTITY_WATCHES_DDL = """\
CREATE TABLE IF NOT EXISTS entity_watches (
    watch_id           TEXT PRIMARY KEY,
    manager_id         TEXT NOT NULL,
    entity_kind        TEXT NOT NULL,
    entity_ref         TEXT NOT NULL,
    state              TEXT NOT NULL DEFAULT 'watching'
                       CHECK (state IN (
                           'watching',
                           'triaging',
                           'waiting_gate',
                           'acting',
                           'human_takeover_paused',
                           'circuit_broken',
                           'resolved'
                       )),
    last_fingerprint   TEXT NOT NULL DEFAULT '',
    attempt_count      INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    max_attempts       INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts >= 1),
    human_takeover     BOOLEAN NOT NULL DEFAULT false,
    bot_allowlist_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata_json      JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (manager_id, entity_kind, entity_ref)
);
CREATE INDEX IF NOT EXISTS idx_entity_watches_manager_state
    ON entity_watches (manager_id, state, updated_at DESC);
"""

_MANAGER_TRUST_POLICIES_DDL = """\
CREATE TABLE IF NOT EXISTS manager_trust_policies (
    policy_id              TEXT PRIMARY KEY,
    manager_id             TEXT NOT NULL,
    action_class           TEXT NOT NULL,
    stakes_level           TEXT NOT NULL DEFAULT 'medium'
                           CHECK (stakes_level IN ('low', 'medium', 'high', 'critical')),
    autonomy_level         TEXT NOT NULL DEFAULT 'L1_confirm'
                           CHECK (autonomy_level IN ('L0_suggest', 'L1_confirm', 'L2_act_notify', 'L3_silent')),
    consecutive_successes  INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_successes >= 0),
    consecutive_rejections INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_rejections >= 0),
    auto_demote_threshold  INTEGER NOT NULL DEFAULT 2 CHECK (auto_demote_threshold >= 1),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (manager_id, action_class)
);
CREATE INDEX IF NOT EXISTS idx_manager_trust_policies_manager
    ON manager_trust_policies (manager_id, action_class);
"""

_MANAGER_SCRATCHPAD_ENTRIES_DDL = """\
CREATE TABLE IF NOT EXISTS manager_scratchpad_entries (
    entry_id      TEXT PRIMARY KEY,
    manager_id    TEXT NOT NULL,
    key           TEXT NOT NULL,
    content       TEXT NOT NULL DEFAULT '',
    pinned        BOOLEAN NOT NULL DEFAULT false,
    archived      BOOLEAN NOT NULL DEFAULT false,
    tidy_batch_id TEXT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_manager_scratchpad_active
    ON manager_scratchpad_entries (manager_id, archived, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_manager_scratchpad_tidy_batch
    ON manager_scratchpad_entries (manager_id, tidy_batch_id)
    WHERE tidy_batch_id IS NOT NULL;
"""

_TABLES = (
    "manager_playbooks",
    "manager_owned_triggers",
    "entity_watches",
    "manager_trust_policies",
    "manager_scratchpad_entries",
)

fresh_ddl = (
    _MANAGER_PLAYBOOKS_DDL
    + "\n"
    + _MANAGER_OWNED_TRIGGERS_DDL
    + "\n"
    + _ENTITY_WATCHES_DDL
    + "\n"
    + _MANAGER_TRUST_POLICIES_DDL
    + "\n"
    + _MANAGER_SCRATCHPAD_ENTRIES_DDL
)

rollback_ddl = """\
DROP TABLE IF EXISTS manager_scratchpad_entries;
DROP TABLE IF EXISTS manager_trust_policies;
DROP TABLE IF EXISTS entity_watches;
DROP TABLE IF EXISTS manager_owned_triggers;
DROP TABLE IF EXISTS manager_playbooks;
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
    await conn.execute(_MANAGER_PLAYBOOKS_DDL)
    await conn.execute(_MANAGER_OWNED_TRIGGERS_DDL)
    await conn.execute(_ENTITY_WATCHES_DDL)
    await conn.execute(_MANAGER_TRUST_POLICIES_DDL)
    await conn.execute(_MANAGER_SCRATCHPAD_ENTRIES_DDL)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name
    )
    return True
