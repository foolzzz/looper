"""Autonomous single Task Room @mention collaboration, 4D metrics, and resident specialists schema (migration 2770).

Adds:
- ``room_messages`` thread/round/delivery/resolution columns, index, and widened ``sender_kind``/``via`` CHECKs;
- widened ``task_outcomes`` ``stop_cause`` and ``failure_kind`` CHECKs for employee-coordinated tasks;
- ``worker_specialists``, ``specialist_memories``, ``specialist_memory_revisions``, and ``live_worker_events`` tables;
- nullable ``task_id``/``coordinator_session_key``, specialist/memory/metrics columns, mutex CHECK, and partial indexes
  on ``live_worker_dispatches``;
- ``human_interventions`` and ``first_worker_started_at`` columns on ``tasks``.
"""

from __future__ import annotations

import asyncpg

from . import OnlineStep, _widen_check

name = "autonomous_room_and_specialists"
order = pending_order = online_order = 2770

_ADD_ROOM_SENDER_KINDS = ("operator",)
_ADD_ROOM_VIAS = ("operator_direct",)
_ADD_OUTCOME_STOP_CAUSES = ("employee_end",)
_ADD_OUTCOME_FAILURE_KINDS = ("employee_failed", "workers_failed")

online = (
    OnlineStep(
        name,
        "autonomous_room_and_specialists_online",
        validate=(
            ("room_messages", "room_messages_sender_kind_check"),
            ("room_messages", "room_messages_via_check"),
            ("task_outcomes", "task_outcomes_stop_cause_check"),
            ("task_outcomes", "task_outcomes_failure_kind_check"),
            ("live_worker_dispatches", "live_worker_dispatches_kind_task_check"),
        ),
    ),
)

_WIDEN_ROOM_SENDER_DDL = _widen_check.ddl(
    "room_messages",
    "sender_kind",
    "room_messages_sender_kind_check",
    _ADD_ROOM_SENDER_KINDS,
)
_WIDEN_ROOM_VIA_DDL = _widen_check.ddl(
    "room_messages",
    "via",
    "room_messages_via_check",
    _ADD_ROOM_VIAS,
)
_WIDEN_OUTCOME_STOP_DDL = _widen_check.ddl(
    "task_outcomes",
    "stop_cause",
    "task_outcomes_stop_cause_check",
    _ADD_OUTCOME_STOP_CAUSES,
)
_WIDEN_OUTCOME_FAILURE_DDL = _widen_check.ddl(
    "task_outcomes",
    "failure_kind",
    "task_outcomes_failure_kind_check",
    _ADD_OUTCOME_FAILURE_KINDS,
)

_ROOM_COLUMNS_DDL = """\
ALTER TABLE room_messages
    ADD COLUMN IF NOT EXISTS thread_id BIGINT REFERENCES room_messages(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS round_no SMALLINT NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS delivery_state TEXT NOT NULL DEFAULT 'pending',
    ADD COLUMN IF NOT EXISTS first_action_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS resolved_by TEXT,
    ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMPTZ;
DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('room_messages') AND conname = 'room_messages_delivery_state_check'
    ) THEN
        ALTER TABLE room_messages ADD CONSTRAINT room_messages_delivery_state_check
            CHECK (delivery_state IN ('pending', 'steered', 'woken', 'resumed', 'queued', 'circuit_broken', 'ignored'));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('room_messages') AND conname = 'room_messages_resolved_by_check'
    ) THEN
        ALTER TABLE room_messages ADD CONSTRAINT room_messages_resolved_by_check
            CHECK (resolved_by IS NULL OR resolved_by IN ('peer', 'coordinator', 'operator', 'timed_out'));
    END IF;
END
$migration$;
CREATE INDEX IF NOT EXISTS idx_room_messages_thread ON room_messages (task_id, thread_id, id);
"""

_SPECIALISTS_DDL = """\
CREATE TABLE IF NOT EXISTS worker_specialists (
    id                        TEXT PRIMARY KEY,
    scope                     TEXT NOT NULL CHECK (scope IN ('global', 'project')),
    project_id                TEXT REFERENCES projects(id) ON DELETE CASCADE,
    parent_specialist_id      TEXT REFERENCES worker_specialists(id) ON DELETE SET NULL,
    slug                      TEXT NOT NULL CHECK (slug ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
    display_name              TEXT NOT NULL CHECK (btrim(display_name) <> '' AND length(display_name) <= 80),
    role_kind                 TEXT NOT NULL DEFAULT 'work' CHECK (role_kind IN ('work', 'review')),
    role_key                  TEXT NOT NULL DEFAULT 'worker',
    charter                   TEXT NOT NULL DEFAULT '',
    owned_paths               JSONB NOT NULL DEFAULT '[]'::jsonb,
    profile_id                TEXT REFERENCES agent_profiles(id) ON DELETE SET NULL,
    worktree_mode             TEXT NOT NULL DEFAULT 'worktree' CHECK (worktree_mode IN ('shared', 'worktree')),
    max_concurrency           INTEGER NOT NULL DEFAULT 2 CHECK (max_concurrency BETWEEN 1 AND 8),
    direct_chat_enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    memory_distill_mode       TEXT NOT NULL DEFAULT 'auto' CHECK (memory_distill_mode IN ('off', 'draft', 'auto')),
    promoted_from_dispatch_id TEXT,
    archived_at               TIMESTAMPTZ,
    created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT worker_specialists_scope_project_check CHECK (
        (scope = 'global' AND project_id IS NULL) OR (scope = 'project' AND project_id IS NOT NULL)
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_worker_specialists_global_slug
    ON worker_specialists (lower(slug)) WHERE scope = 'global' AND archived_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_worker_specialists_project_slug
    ON worker_specialists (project_id, lower(slug)) WHERE scope = 'project' AND archived_at IS NULL;

CREATE TABLE IF NOT EXISTS specialist_memories (
    specialist_id              TEXT PRIMARY KEY REFERENCES worker_specialists(id) ON DELETE CASCADE,
    version                    INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    sections                   JSONB NOT NULL DEFAULT '{}'::jsonb,
    rendered_markdown          TEXT NOT NULL DEFAULT '',
    content_sha256             TEXT NOT NULL DEFAULT '',
    last_distilled_dispatch_id TEXT,
    last_distilled_at          TIMESTAMPTZ,
    updated_by                 TEXT NOT NULL DEFAULT 'system' CHECK (updated_by IN ('system', 'operator', 'distiller')),
    updated_at                 TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS specialist_memory_revisions (
    id                 BIGSERIAL PRIMARY KEY,
    specialist_id      TEXT NOT NULL REFERENCES worker_specialists(id) ON DELETE CASCADE,
    version            INTEGER NOT NULL,
    base_version       INTEGER NOT NULL DEFAULT 0,
    state              TEXT NOT NULL CHECK (state IN ('draft', 'applied', 'rejected', 'superseded')),
    source_dispatch_id TEXT,
    source_task_id     TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    sections           JSONB NOT NULL,
    diff_summary       TEXT NOT NULL DEFAULT '',
    record_id          BIGINT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (specialist_id, version)
);
"""

_DISPATCHES_AND_EVENTS_DDL = """\
ALTER TABLE live_worker_dispatches
    ALTER COLUMN task_id DROP NOT NULL,
    ALTER COLUMN coordinator_session_key DROP NOT NULL;
ALTER TABLE live_worker_dispatches
    ADD COLUMN IF NOT EXISTS specialist_id         TEXT REFERENCES worker_specialists(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS project_id            TEXT REFERENCES projects(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS dispatch_kind         TEXT NOT NULL DEFAULT 'task',
    ADD COLUMN IF NOT EXISTS chat_session_id       TEXT,
    ADD COLUMN IF NOT EXISTS memory_version_used   INTEGER,
    ADD COLUMN IF NOT EXISTS knowledge_sha256      TEXT,
    ADD COLUMN IF NOT EXISTS lease_owner           TEXT,
    ADD COLUMN IF NOT EXISTS active_ms             BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cold_start_ms         BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS wasted_active_ms      BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS output_tokens         BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cache_creation_tokens BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cost_usd              DOUBLE PRECISION NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS wasted_turns          INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS wasted_cost_usd       DOUBLE PRECISION NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS total_fast_fix_rounds INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS review_rejections     INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS first_pass_approved   BOOLEAN;
DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('live_worker_dispatches') AND conname = 'live_worker_dispatches_dispatch_kind_check'
    ) THEN
        ALTER TABLE live_worker_dispatches ADD CONSTRAINT live_worker_dispatches_dispatch_kind_check
            CHECK (dispatch_kind IN ('task', 'direct_chat'));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('live_worker_dispatches') AND conname = 'live_worker_dispatches_kind_task_check'
    ) THEN
        ALTER TABLE live_worker_dispatches ADD CONSTRAINT live_worker_dispatches_kind_task_check
            CHECK (
                (dispatch_kind = 'task' AND task_id IS NOT NULL)
                OR (dispatch_kind = 'direct_chat' AND task_id IS NULL)
            ) NOT VALID;
    END IF;
END
$migration$;
CREATE UNIQUE INDEX IF NOT EXISTS idx_live_worker_direct_chat_active
    ON live_worker_dispatches (specialist_id, COALESCE(project_id, ''))
    WHERE dispatch_kind = 'direct_chat' AND specialist_id IS NOT NULL AND state IN ('starting', 'working', 'idle');
CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_specialist_active
    ON live_worker_dispatches (specialist_id, state)
    WHERE specialist_id IS NOT NULL AND state IN ('starting', 'working', 'idle', 'stopping');
CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_chat_session
    ON live_worker_dispatches (chat_session_id) WHERE chat_session_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS live_worker_events (
    id          BIGSERIAL PRIMARY KEY,
    dispatch_id TEXT NOT NULL REFERENCES live_worker_dispatches(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    actor       TEXT NOT NULL DEFAULT 'worker' CHECK (actor IN ('operator', 'coordinator', 'worker', 'room', 'system')),
    text        TEXT NOT NULL DEFAULT '',
    metadata    JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (dispatch_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_live_worker_events_dispatch_seq ON live_worker_events (dispatch_id, seq DESC);
"""

_TASKS_COLUMNS_DDL = """\
ALTER TABLE tasks
    ADD COLUMN IF NOT EXISTS human_interventions     INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS first_worker_started_at TIMESTAMPTZ;
"""

fresh_ddl = (
    _ROOM_COLUMNS_DDL
    + _WIDEN_ROOM_SENDER_DDL
    + "ALTER TABLE room_messages VALIDATE CONSTRAINT room_messages_sender_kind_check;\n"
    + _WIDEN_ROOM_VIA_DDL
    + "ALTER TABLE room_messages VALIDATE CONSTRAINT room_messages_via_check;\n"
    + _WIDEN_OUTCOME_STOP_DDL
    + "ALTER TABLE task_outcomes VALIDATE CONSTRAINT task_outcomes_stop_cause_check;\n"
    + _WIDEN_OUTCOME_FAILURE_DDL
    + "ALTER TABLE task_outcomes VALIDATE CONSTRAINT task_outcomes_failure_kind_check;\n"
    + _SPECIALISTS_DDL
    + _DISPATCHES_AND_EVENTS_DDL
    + "ALTER TABLE live_worker_dispatches VALIDATE CONSTRAINT live_worker_dispatches_kind_task_check;\n"
    + _TASKS_COLUMNS_DDL
)

rollback_ddl = """\
ALTER TABLE tasks DROP COLUMN IF EXISTS first_worker_started_at;
ALTER TABLE tasks DROP COLUMN IF EXISTS human_interventions;
DROP TABLE IF EXISTS live_worker_events;
DROP INDEX IF EXISTS idx_live_worker_dispatches_chat_session;
DROP INDEX IF EXISTS idx_live_worker_dispatches_specialist_active;
DROP INDEX IF EXISTS idx_live_worker_direct_chat_active;
ALTER TABLE live_worker_dispatches DROP CONSTRAINT IF EXISTS live_worker_dispatches_kind_task_check;
ALTER TABLE live_worker_dispatches DROP CONSTRAINT IF EXISTS live_worker_dispatches_dispatch_kind_check;
ALTER TABLE live_worker_dispatches
    DROP COLUMN IF EXISTS first_pass_approved,
    DROP COLUMN IF EXISTS review_rejections,
    DROP COLUMN IF EXISTS total_fast_fix_rounds,
    DROP COLUMN IF EXISTS wasted_cost_usd,
    DROP COLUMN IF EXISTS wasted_turns,
    DROP COLUMN IF EXISTS cost_usd,
    DROP COLUMN IF EXISTS cache_creation_tokens,
    DROP COLUMN IF EXISTS output_tokens,
    DROP COLUMN IF EXISTS wasted_active_ms,
    DROP COLUMN IF EXISTS cold_start_ms,
    DROP COLUMN IF EXISTS active_ms,
    DROP COLUMN IF EXISTS lease_owner,
    DROP COLUMN IF EXISTS knowledge_sha256,
    DROP COLUMN IF EXISTS memory_version_used,
    DROP COLUMN IF EXISTS chat_session_id,
    DROP COLUMN IF EXISTS dispatch_kind,
    DROP COLUMN IF EXISTS project_id,
    DROP COLUMN IF EXISTS specialist_id;
DROP TABLE IF EXISTS specialist_memory_revisions;
DROP TABLE IF EXISTS specialist_memories;
DROP TABLE IF EXISTS worker_specialists;
DROP INDEX IF EXISTS idx_room_messages_thread;
ALTER TABLE room_messages DROP CONSTRAINT IF EXISTS room_messages_resolved_by_check;
ALTER TABLE room_messages DROP CONSTRAINT IF EXISTS room_messages_delivery_state_check;
ALTER TABLE room_messages
    DROP COLUMN IF EXISTS resolved_at,
    DROP COLUMN IF EXISTS resolved_by,
    DROP COLUMN IF EXISTS first_action_at,
    DROP COLUMN IF EXISTS delivery_state,
    DROP COLUMN IF EXISTS round_no,
    DROP COLUMN IF EXISTS thread_id;
"""


async def _missing_objects(conn: asyncpg.Connection) -> bool:
    for tbl in ("worker_specialists", "specialist_memories", "specialist_memory_revisions", "live_worker_events"):
        if not bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", tbl)):
            return True
    room_cols = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'room_messages' "
        "AND column_name IN ('thread_id', 'round_no', 'delivery_state', 'first_action_at', 'resolved_by', 'resolved_at')"
    )
    if int(room_cols or 0) < 6:
        return True
    disp_cols = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'live_worker_dispatches' "
        "AND column_name IN ('specialist_id', 'project_id', 'dispatch_kind', 'chat_session_id', "
        "'memory_version_used', 'knowledge_sha256', 'lease_owner', 'active_ms', 'cold_start_ms', "
        "'wasted_active_ms', 'output_tokens', 'cache_creation_tokens', 'cost_usd', 'wasted_turns', "
        "'wasted_cost_usd', 'total_fast_fix_rounds', 'review_rejections', 'first_pass_approved')"
    )
    if int(disp_cols or 0) < 18:
        return True
    task_cols = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'tasks' "
        "AND column_name IN ('human_interventions', 'first_worker_started_at')"
    )
    if int(task_cols or 0) < 2:
        return True
    nullable_task = await conn.fetchval(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'live_worker_dispatches' AND column_name = 'task_id'"
    )
    if nullable_task != "YES":
        return True
    has_kind_task = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_constraint "
        "WHERE conrelid = to_regclass('live_worker_dispatches') AND conname = 'live_worker_dispatches_kind_task_check')"
    )
    return not bool(has_kind_task)


async def pending(conn: asyncpg.Connection) -> bool:
    if await _widen_check.pending(conn, "room_messages", "sender_kind", _ADD_ROOM_SENDER_KINDS):
        return True
    if await _widen_check.pending(conn, "room_messages", "via", _ADD_ROOM_VIAS):
        return True
    if await _widen_check.pending(conn, "task_outcomes", "stop_cause", _ADD_OUTCOME_STOP_CAUSES):
        return True
    if await _widen_check.pending(conn, "task_outcomes", "failure_kind", _ADD_OUTCOME_FAILURE_KINDS):
        return True
    return await _missing_objects(conn)


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    del sql, state
    did_work = False
    from .. import connection as legacy

    room_sender_pending = await _widen_check.pending(conn, "room_messages", "sender_kind", _ADD_ROOM_SENDER_KINDS)
    room_via_pending = await _widen_check.pending(conn, "room_messages", "via", _ADD_ROOM_VIAS)
    outcome_stop_pending = await _widen_check.pending(conn, "task_outcomes", "stop_cause", _ADD_OUTCOME_STOP_CAUSES)
    outcome_fail_pending = await _widen_check.pending(conn, "task_outcomes", "failure_kind", _ADD_OUTCOME_FAILURE_KINDS)
    objects_missing = await _missing_objects(conn)

    if any((room_sender_pending, room_via_pending, outcome_stop_pending, outcome_fail_pending, objects_missing)):
        did_work = True
        if objects_missing:
            await conn.execute(_ROOM_COLUMNS_DDL)
            await conn.execute(_SPECIALISTS_DDL)
            await conn.execute(_DISPATCHES_AND_EVENTS_DDL)
            await conn.execute(_TASKS_COLUMNS_DDL)
        if room_sender_pending:
            await conn.execute(_WIDEN_ROOM_SENDER_DDL)
        if room_via_pending:
            await conn.execute(_WIDEN_ROOM_VIA_DDL)
        if outcome_stop_pending:
            await conn.execute(_WIDEN_OUTCOME_STOP_DDL)
        if outcome_fail_pending:
            await conn.execute(_WIDEN_OUTCOME_FAILURE_DDL)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    elif await legacy._unvalidated(conn, name):
        did_work = True
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    return did_work
