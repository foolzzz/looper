"""``manager_untrusted_reads``, ``schedule_untrusted_inputs``, and the further sources ``tasks.untrusted_inputs``
takes.

A row says that a Manager's session read content from elsewhere of that kind (``db.tasks.UntrustedInput``): one per
session and kind, so one session's read never takes another's place. ``agent_sessions.leads_session_id`` stays and
is still read. A row of ``schedule_untrusted_inputs`` says what was read when a model wrote a schedule. The tasks' check is rebuilt ``NOT VALID`` (every stored value passes it) and validated after commit.

``rollback_ddl`` drops the table for a test. Startup does not run it.
"""

from . import OnlineStep

name = "untrusted_reads"
order = 2240
pending_order = 2240
online_order = 2240
online = (OnlineStep(name, "untrusted_reads_online", validate=(("tasks", "tasks_untrusted_inputs_check"),)),)

_CHECK = """\
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_untrusted_inputs_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_untrusted_inputs_check CHECK (untrusted_inputs <@ ARRAY[
    'leads', 'intent', 'vault_inbox', 'chat_history', 'chat_content', 'records', 'unknown']::text[]) NOT VALID;
"""
_TABLE = """\
CREATE TABLE IF NOT EXISTS manager_untrusted_reads (
    agent_id    TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    source      TEXT NOT NULL,
    PRIMARY KEY (agent_id, session_id, source)
);
CREATE TABLE IF NOT EXISTS schedule_untrusted_inputs (
    schedule_id TEXT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    source      TEXT NOT NULL,
    PRIMARY KEY (schedule_id, source)
);
"""
fresh_ddl = _CHECK + "ALTER TABLE tasks VALIDATE CONSTRAINT tasks_untrusted_inputs_check;\n" + _TABLE
rollback_ddl = "DROP TABLE IF EXISTS manager_untrusted_reads; DROP TABLE IF EXISTS schedule_untrusted_inputs"


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return await conn.fetchval("SELECT to_regclass('manager_untrusted_reads') IS NULL")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_CHECK + _TABLE)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
