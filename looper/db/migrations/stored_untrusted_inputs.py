"""``schedule_untrusted_inputs`` and ``prompt_untrusted_inputs``: what was read when a model wrote something that
goes into later tasks.

A row of the first is of a schedule; one of the second is of a prompt text (a project's background, an Agent
Profile's custom prompt, a settings layer's harness prompt or boundaries), keyed by the text's SHA-256, so a copy of
the text keeps it and another text in its place has none. A database that already has the first table keeps it.

``rollback_ddl`` drops the tables for a test. Startup does not run it.
"""

name = "stored_untrusted_inputs"
order = 2250
pending_order = 2250

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS schedule_untrusted_inputs (
    schedule_id TEXT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    source      TEXT NOT NULL,
    PRIMARY KEY (schedule_id, source)
);
CREATE TABLE IF NOT EXISTS prompt_untrusted_inputs (
    text_sha256 TEXT NOT NULL,
    source      TEXT NOT NULL,
    PRIMARY KEY (text_sha256, source)
);
"""
rollback_ddl = "DROP TABLE IF EXISTS schedule_untrusted_inputs; DROP TABLE IF EXISTS prompt_untrusted_inputs"


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return await conn.fetchval("SELECT to_regclass('prompt_untrusted_inputs') IS NULL")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
