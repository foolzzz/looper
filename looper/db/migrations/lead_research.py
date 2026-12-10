"""Intents made for a message lead, and the research task that reads for one: ``intents.via = 'lead'``,
``intents.lead_id`` and ``intents.research_task_id``.

``via`` gains the value ``lead`` (the check is widened from the values it has now, ``NOT VALID`` first and validated
online after commit, so no scan holds the schema lock). Both new columns are nullable with ``SET NULL`` foreign keys
added ``NOT VALID`` on upgrade and validated online after commit: deleting the lead or the task leaves the intent
readable. A partial unique index built concurrently in the online step allows one lead-made intent per lead, which is
what makes two concurrent requests for the same lead create one intent.
"""

from __future__ import annotations

from . import OnlineStep, _widen_check

name = "lead_research"
order = pending_order = online_order = 2610

UNIQUE_INDEXES = (
    ("idx_intents_lead", "ON intents (lead_id) WHERE via = 'lead'"),
)

_VIA_WIDEN_DDL = _widen_check.ddl("intents", "via", "intents_via_check", ("lead",))

_FK_CONSTRAINTS: tuple[tuple[str, str], ...] = (
    ("intents_lead_id_fkey", "FOREIGN KEY (lead_id) REFERENCES message_leads(id) ON DELETE SET NULL"),
    ("intents_research_task_id_fkey", "FOREIGN KEY (research_task_id) REFERENCES tasks(id) ON DELETE SET NULL"),
)

_APPLY_FK_DDL = (
    "DO $$\nBEGIN\n"
    + "\n".join(
        f"    IF NOT EXISTS (\n"
        f"        SELECT 1 FROM pg_constraint\n"
        f"        WHERE conname = '{cname}' AND conrelid = 'intents'::regclass\n"
        f"    ) THEN\n"
        f"        ALTER TABLE intents ADD CONSTRAINT {cname} {defn} NOT VALID;\n"
        f"    END IF;"
        for cname, defn in _FK_CONSTRAINTS
    )
    + "\nEND $$;\n"
)

fresh_ddl = (
    """
ALTER TABLE intents ADD COLUMN IF NOT EXISTS lead_id BIGINT;
ALTER TABLE intents ADD COLUMN IF NOT EXISTS research_task_id TEXT;
"""
    + "".join(
        f"ALTER TABLE intents DROP CONSTRAINT IF EXISTS {cname};\n"
        f"ALTER TABLE intents ADD CONSTRAINT {cname} {defn};\n"
        for cname, defn in _FK_CONSTRAINTS
    )
    + _VIA_WIDEN_DDL
    + "ALTER TABLE intents VALIDATE CONSTRAINT intents_via_check;\n"
    + "".join(f"CREATE UNIQUE INDEX IF NOT EXISTS {idx} {defn};\n" for idx, defn in UNIQUE_INDEXES)
)

_APPLY_DDL = (
    """
ALTER TABLE intents ADD COLUMN IF NOT EXISTS lead_id BIGINT;
ALTER TABLE intents ADD COLUMN IF NOT EXISTS research_task_id TEXT;
"""
    + _APPLY_FK_DDL
    + _VIA_WIDEN_DDL
)

rollback_ddl = """
DROP INDEX IF EXISTS idx_intents_lead;
ALTER TABLE intents DROP CONSTRAINT IF EXISTS intents_research_task_id_fkey;
ALTER TABLE intents DROP CONSTRAINT IF EXISTS intents_lead_id_fkey;
ALTER TABLE intents DROP COLUMN IF EXISTS research_task_id;
ALTER TABLE intents DROP COLUMN IF EXISTS lead_id;
"""

online = (
    OnlineStep(
        migration=name,
        marker="lead_research_online",
        validate=(
            ("intents", "intents_lead_id_fkey"),
            ("intents", "intents_research_task_id_fkey"),
            ("intents", "intents_via_check"),
        ),
        unique_indexes=UNIQUE_INDEXES,
    ),
)


async def pending(conn) -> bool:
    # The marker can outlive columns, foreign keys or checks another upgrade recreated.
    cols_and_fks = bool(
        await conn.fetchval(
            """
            SELECT (SELECT count(*) FROM pg_attribute
                    WHERE attrelid = to_regclass('intents')
                      AND attname IN ('lead_id', 'research_task_id')
                      AND attnum > 0 AND NOT attisdropped) = 2
               AND (SELECT count(*) FROM pg_constraint
                    WHERE conrelid = to_regclass('intents')
                      AND conname IN ('intents_lead_id_fkey', 'intents_research_task_id_fkey')) = 2
            """
        )
    )
    if not cols_and_fks:
        return True
    return await _widen_check.pending(conn, "intents", "via", ("lead",))


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_APPLY_DDL)
    await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
