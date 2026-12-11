"""Add the task_reader and task_entry capability sets and the columns task visibility reads (tasks.origin_chat,
tasks.origin_sender). Existing tasks get their chat from origin_session; their sender stays unknown. Existing
bindings keep the scope they have: only a suggestion (display only) is recomputed."""

name = "chat_scope_task_grants"
order = pending_order = 2350
rollback_ddl = """
ALTER TABLE tasks DROP COLUMN IF EXISTS origin_chat, DROP COLUMN IF EXISTS origin_sender;
UPDATE manager_chat_bindings SET suggested_scope = NULL WHERE suggested_scope IN ('task_reader', 'task_entry');
DELETE FROM capability_set_versions WHERE set_id IN ('task_reader', 'task_entry');
DELETE FROM capability_sets WHERE id IN ('task_reader', 'task_entry');
"""

_TASKS = ('{"kind": "tasks", "projects": "manager", "actions": %s, "visibility": "chat", "templates_only": false}')
_READER = '[{"kind": "chat"}, ' + _TASKS % '["read"]' + "]"
_ENTRY = '[{"kind": "chat"}, ' + _TASKS % '["read", "create", "instruct", "start", "stop", "restart"]' + "]"
fresh_ddl = f"""
ALTER TABLE capability_sets DROP CONSTRAINT IF EXISTS capability_sets_id_check, ADD CONSTRAINT capability_sets_id_check
    CHECK (id IN ('chat_only', 'task_reader', 'task_entry', 'readonly_qa', 'full', 'legacy')
           OR id ~ '^set-[a-z][a-z0-9-]{{1,30}}$');
INSERT INTO capability_sets (id, name, builtin, current_version) VALUES
    ('task_reader', 'Task reader', true, 1), ('task_entry', 'Task entry', true, 1)
ON CONFLICT (id) DO NOTHING;
INSERT INTO capability_set_versions (set_id, version, items) VALUES
    ('task_reader', 1, '{_READER}'), ('task_entry', 1, '{_ENTRY}')
ON CONFLICT (set_id, version) DO NOTHING;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS origin_chat TEXT, ADD COLUMN IF NOT EXISTS origin_sender TEXT;
CREATE INDEX IF NOT EXISTS idx_tasks_origin_chat ON tasks (origin_chat, created_at DESC) WHERE origin_chat IS NOT NULL;
"""
_BACKFILL = """
UPDATE tasks SET origin_chat = regexp_replace(origin_session, '~[0-9a-f]{16}$', '')
 WHERE origin_session IS NOT NULL AND origin_chat IS NULL;
UPDATE manager_chat_bindings b SET suggested_scope = 'task_entry'
  FROM managers m WHERE m.id = b.manager_id AND m.tools = 'tasks' AND b.legacy_allowed AND b.suggested_scope IS NULL;
"""


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT to_regclass('capability_sets') IS NULL"):
        return False  # the base migration runs first
    columns = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'tasks' AND column_name IN ('origin_chat', 'origin_sender')")
    return columns != 2 or not await conn.fetchval(
        "SELECT count(*) = 2 FROM capability_sets WHERE id IN ('task_reader', 'task_entry')")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    backfill = not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'tasks' AND column_name = 'origin_chat')")
    await conn.execute(fresh_ddl)
    if backfill:
        await conn.execute(_BACKFILL)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
