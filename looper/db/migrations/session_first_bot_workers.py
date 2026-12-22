"""Session-first workspace attributes, mutable ``session.project_id``, and recursive Worker trees (migration 2780).

Adds:
- ``workspace`` kind on ``manager_sessions`` (``workspace:web:ws-<32 hex>``);
- first-class session columns on ``manager_sessions``: ``title``, mutable nullable ``project_id``,
  ``lifecycle_state`` (``'active'`` | ``'archived'``), ``archived_at``, ``auto_archive_idle_seconds``,
  ``primary_work_dir``, ``worktree_path``, ``worktree_branch``, ``last_error``, and ``legacy_task_id``;
- recursive tree columns ``parent_dispatch_id`` and ``tree_depth`` (``1..4``) plus ``dispatch_kind = 'session'``
  on ``live_worker_dispatches`` so Bot-owned Worker Sessions work without requiring a ``task_id`` or single project.
"""

from __future__ import annotations

import asyncpg

from . import OnlineStep, _widen_check, printed_check

name = "session_first_bot_workers"
order = pending_order = online_order = 2780

_ADD_SESSION_KINDS = ("workspace",)
_ADD_DISPATCH_KINDS = ("session",)

_KIND_TASK_PREDICATE = (
    "CHECK ("
    "(dispatch_kind = 'task' AND task_id IS NOT NULL) "
    "OR (dispatch_kind = 'session' AND coordinator_session_key IS NOT NULL) "
    "OR (dispatch_kind = 'direct_chat' AND task_id IS NULL)"
    ")"
)

online = (
    OnlineStep(
        name,
        "session_first_bot_workers_online",
        validate=(
            ("manager_sessions", "manager_sessions_kind_check"),
            ("manager_sessions", "manager_sessions_lifecycle_state_check"),
            ("manager_sessions", "manager_sessions_auto_archive_check"),
            ("live_worker_dispatches", "live_worker_dispatches_dispatch_kind_check"),
            ("live_worker_dispatches", "live_worker_dispatches_kind_task_check"),
            ("live_worker_dispatches", "live_worker_dispatches_tree_depth_check"),
        ),
    ),
)

_WIDEN_SESSION_KIND_DDL = _widen_check.ddl(
    "manager_sessions",
    "kind",
    "manager_sessions_kind_check",
    _ADD_SESSION_KINDS,
)

_WIDEN_DISPATCH_KIND_DDL = _widen_check.ddl(
    "live_worker_dispatches",
    "dispatch_kind",
    "live_worker_dispatches_dispatch_kind_check",
    _ADD_DISPATCH_KINDS,
)

_MANAGER_SESSIONS_DDL = """\
ALTER TABLE manager_sessions
    ADD COLUMN IF NOT EXISTS title                     TEXT,
    ADD COLUMN IF NOT EXISTS project_id                TEXT REFERENCES projects(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS lifecycle_state           TEXT NOT NULL DEFAULT 'active',
    ADD COLUMN IF NOT EXISTS archived_at               TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS auto_archive_idle_seconds INTEGER,
    ADD COLUMN IF NOT EXISTS primary_work_dir          TEXT,
    ADD COLUMN IF NOT EXISTS worktree_path             TEXT,
    ADD COLUMN IF NOT EXISTS worktree_branch           TEXT,
    ADD COLUMN IF NOT EXISTS last_error                TEXT,
    ADD COLUMN IF NOT EXISTS legacy_task_id            TEXT REFERENCES tasks(id) ON DELETE SET NULL;
DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('manager_sessions')
          AND conname = 'manager_sessions_lifecycle_state_check'
    ) THEN
        ALTER TABLE manager_sessions ADD CONSTRAINT manager_sessions_lifecycle_state_check
            CHECK (lifecycle_state IN ('active', 'archived')) NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('manager_sessions')
          AND conname = 'manager_sessions_auto_archive_check'
    ) THEN
        ALTER TABLE manager_sessions ADD CONSTRAINT manager_sessions_auto_archive_check
            CHECK (auto_archive_idle_seconds IS NULL OR auto_archive_idle_seconds >= 60) NOT VALID;
    END IF;
END
$migration$;
CREATE UNIQUE INDEX IF NOT EXISTS idx_manager_sessions_legacy_task
    ON manager_sessions (legacy_task_id)
    WHERE legacy_task_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_manager_sessions_bot_lifecycle
    ON manager_sessions (manager_id, lifecycle_state, last_active_at DESC);
CREATE INDEX IF NOT EXISTS idx_manager_sessions_project
    ON manager_sessions (project_id, lifecycle_state, last_active_at DESC)
    WHERE project_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_manager_sessions_auto_archive
    ON manager_sessions (last_active_at)
    WHERE lifecycle_state = 'active' AND auto_archive_idle_seconds IS NOT NULL;
"""

_DISPATCHES_DDL = f"""\
ALTER TABLE live_worker_dispatches
    ADD COLUMN IF NOT EXISTS parent_dispatch_id TEXT REFERENCES live_worker_dispatches(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS tree_depth         INTEGER NOT NULL DEFAULT 1;
DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('live_worker_dispatches')
          AND conname = 'live_worker_dispatches_tree_depth_check'
    ) THEN
        ALTER TABLE live_worker_dispatches ADD CONSTRAINT live_worker_dispatches_tree_depth_check
            CHECK (tree_depth BETWEEN 1 AND 4) NOT VALID;
    END IF;
END
$migration$;
ALTER TABLE live_worker_dispatches
    DROP CONSTRAINT IF EXISTS live_worker_dispatches_kind_task_check,
    ADD CONSTRAINT live_worker_dispatches_kind_task_check
        {_KIND_TASK_PREDICATE} NOT VALID;
CREATE UNIQUE INDEX IF NOT EXISTS idx_live_worker_session_active_seat
    ON live_worker_dispatches (manager_id, coordinator_session_key, seat_key)
    WHERE dispatch_kind = 'session'
      AND coordinator_session_key IS NOT NULL
      AND state IN ('starting', 'working', 'idle', 'stopping');
CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_bot_session
    ON live_worker_dispatches (manager_id, coordinator_session_key, created_at ASC)
    WHERE coordinator_session_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_parent
    ON live_worker_dispatches (parent_dispatch_id, created_at ASC)
    WHERE parent_dispatch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_project
    ON live_worker_dispatches (project_id, updated_at DESC)
    WHERE project_id IS NOT NULL;
"""

fresh_ddl = (
    _WIDEN_SESSION_KIND_DDL
    + "ALTER TABLE manager_sessions VALIDATE CONSTRAINT manager_sessions_kind_check;\n"
    + _MANAGER_SESSIONS_DDL
    + "ALTER TABLE manager_sessions VALIDATE CONSTRAINT manager_sessions_lifecycle_state_check;\n"
    + "ALTER TABLE manager_sessions VALIDATE CONSTRAINT manager_sessions_auto_archive_check;\n"
    + _WIDEN_DISPATCH_KIND_DDL
    + "ALTER TABLE live_worker_dispatches VALIDATE CONSTRAINT live_worker_dispatches_dispatch_kind_check;\n"
    + _DISPATCHES_DDL
    + "ALTER TABLE live_worker_dispatches VALIDATE CONSTRAINT live_worker_dispatches_tree_depth_check;\n"
    + "ALTER TABLE live_worker_dispatches VALIDATE CONSTRAINT live_worker_dispatches_kind_task_check;\n"
)

rollback_ddl = """\
DROP INDEX IF EXISTS idx_live_worker_dispatches_project;
DROP INDEX IF EXISTS idx_live_worker_dispatches_parent;
DROP INDEX IF EXISTS idx_live_worker_dispatches_bot_session;
DROP INDEX IF EXISTS idx_live_worker_session_active_seat;
ALTER TABLE live_worker_dispatches
    DROP CONSTRAINT IF EXISTS live_worker_dispatches_tree_depth_check,
    DROP COLUMN IF EXISTS tree_depth,
    DROP COLUMN IF EXISTS parent_dispatch_id;
DROP INDEX IF EXISTS idx_manager_sessions_auto_archive;
DROP INDEX IF EXISTS idx_manager_sessions_project;
DROP INDEX IF EXISTS idx_manager_sessions_bot_lifecycle;
DROP INDEX IF EXISTS idx_manager_sessions_legacy_task;
ALTER TABLE manager_sessions
    DROP CONSTRAINT IF EXISTS manager_sessions_auto_archive_check,
    DROP CONSTRAINT IF EXISTS manager_sessions_lifecycle_state_check,
    DROP COLUMN IF EXISTS legacy_task_id,
    DROP COLUMN IF EXISTS last_error,
    DROP COLUMN IF EXISTS worktree_branch,
    DROP COLUMN IF EXISTS worktree_path,
    DROP COLUMN IF EXISTS primary_work_dir,
    DROP COLUMN IF EXISTS auto_archive_idle_seconds,
    DROP COLUMN IF EXISTS archived_at,
    DROP COLUMN IF EXISTS lifecycle_state,
    DROP COLUMN IF EXISTS project_id,
    DROP COLUMN IF EXISTS title;
"""


async def _kind_task_check_needs_update(conn: asyncpg.Connection) -> bool:
    definition = await conn.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = to_regclass('live_worker_dispatches') "
        "AND conname = 'live_worker_dispatches_kind_task_check'"
    )
    if not definition:
        return True
    actual = printed_check(str(definition)).replace("(", "").replace(")", "")
    expected = printed_check(_KIND_TASK_PREDICATE).replace("(", "").replace(")", "")
    return actual != expected


async def _missing_objects(conn: asyncpg.Connection) -> bool:
    ms_cols = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'manager_sessions' "
        "AND column_name IN ('title', 'project_id', 'lifecycle_state', 'archived_at', "
        "'auto_archive_idle_seconds', 'primary_work_dir', 'worktree_path', 'worktree_branch', "
        "'last_error', 'legacy_task_id')"
    )
    if int(ms_cols or 0) < 10:
        return True
    disp_cols = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'live_worker_dispatches' "
        "AND column_name IN ('parent_dispatch_id', 'tree_depth')"
    )
    if int(disp_cols or 0) < 2:
        return True
    return await _kind_task_check_needs_update(conn)


async def pending(conn: asyncpg.Connection) -> bool:
    if await _widen_check.pending(conn, "manager_sessions", "kind", _ADD_SESSION_KINDS):
        return True
    if await _widen_check.pending(conn, "live_worker_dispatches", "dispatch_kind", _ADD_DISPATCH_KINDS):
        return True
    return await _missing_objects(conn)


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    del sql, state
    did_work = False
    from .. import connection as legacy

    session_kind_pending = await _widen_check.pending(conn, "manager_sessions", "kind", _ADD_SESSION_KINDS)
    dispatch_kind_pending = await _widen_check.pending(
        conn, "live_worker_dispatches", "dispatch_kind", _ADD_DISPATCH_KINDS
    )
    objects_missing = await _missing_objects(conn)

    if any((session_kind_pending, dispatch_kind_pending, objects_missing)):
        did_work = True
        if session_kind_pending:
            await conn.execute(_WIDEN_SESSION_KIND_DDL)
        if dispatch_kind_pending:
            await conn.execute(_WIDEN_DISPATCH_KIND_DDL)
        if objects_missing:
            await conn.execute(_MANAGER_SESSIONS_DDL)
            await conn.execute(_DISPATCHES_DDL)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    elif await legacy._unvalidated(conn, name):
        did_work = True
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    return did_work
