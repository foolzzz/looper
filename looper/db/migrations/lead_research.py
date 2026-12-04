"""Intents made for a message lead, and the research task that reads for one: ``intents.via = 'lead'``,
``intents.lead_id`` and ``intents.research_task_id``.

``via`` gains the value ``lead`` (the check is widened from the values it has now, ``NOT VALID`` first and validated
after, so no scan holds the schema lock). Both new columns are nullable with a ``SET NULL`` foreign key: deleting the
lead or the task leaves the intent readable. A partial unique index allows one lead-made intent per lead, which is what
makes two concurrent requests for the same lead create one intent.
"""

from . import _widen_check

name = "lead_research"
order = 2350
pending_order = 2350
fresh_ddl = """
ALTER TABLE intents ADD COLUMN IF NOT EXISTS lead_id BIGINT REFERENCES message_leads(id) ON DELETE SET NULL;
ALTER TABLE intents ADD COLUMN IF NOT EXISTS research_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL;
"""
fresh_ddl += _widen_check.ddl("intents", "via", "intents_via_check", ("lead",))
fresh_ddl += """
ALTER TABLE intents VALIDATE CONSTRAINT intents_via_check;
CREATE UNIQUE INDEX IF NOT EXISTS idx_intents_lead ON intents (lead_id) WHERE via = 'lead';
"""
rollback_ddl = """
DROP INDEX IF EXISTS idx_intents_lead;
ALTER TABLE intents DROP COLUMN IF EXISTS research_task_id;
ALTER TABLE intents DROP COLUMN IF EXISTS lead_id;
"""


async def pending(conn):
    # The marker can outlive columns or checks another upgrade recreated.
    return not await conn.fetchval(
        "SELECT (SELECT count(*) FROM pg_attribute WHERE attrelid = to_regclass('intents') "
        "AND attname IN ('lead_id', 'research_task_id') AND attnum > 0 AND NOT attisdropped) = 2 "
        "AND EXISTS (SELECT 1 FROM pg_index WHERE indexrelid = to_regclass('idx_intents_lead') "
        "AND indrelid = to_regclass('intents') AND indisunique AND indisvalid AND indisready) "
        "AND EXISTS (SELECT 1 FROM pg_constraint c "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) "
        "WHERE c.conrelid = to_regclass('intents') AND c.contype = 'c' AND a.attname = 'via' "
        "AND a.attnum > 0 AND NOT a.attisdropped AND cardinality(c.conkey) = 1 "
        "AND strpos(pg_get_constraintdef(c.oid), $1) > 0)", "'lead'")


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        # IF NOT EXISTS would keep a same-named index with another definition.
        await conn.execute("DROP INDEX IF EXISTS idx_intents_lead")
        await conn.execute(fresh_ddl)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return did_work
