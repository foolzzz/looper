"""Widen the llm_records failure check with the host_overload transient cause.

The check spans two columns (failure_class, failure_cause), so the single-column ``_widen_check`` helper does not
apply. The new predicate is rebuilt from ``failures.check_sql`` (the single source of truth), added ``NOT VALID`` so
no scan holds the schema lock; its validation is the online step below.
"""

from . import OnlineStep

name = "host_overload_failure"
order = pending_order = online_order = 2380

_CONSTRAINT = "llm_records_failure_check"
online = (OnlineStep(name, f"{name}_online", validate=(("llm_records", _CONSTRAINT),)),)


async def _definition(conn) -> str:
    return await conn.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = to_regclass('llm_records') AND conname = $1", _CONSTRAINT) or ""


async def pending(conn) -> bool:
    """The check misses host_overload. A fresh schema (whose schema.sql already names it) reports not pending."""
    definition = await _definition(conn)
    if not definition:
        return False
    return "'host_overload'" not in definition


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    from ...agents.failures import check_sql

    await conn.execute(f"ALTER TABLE llm_records DROP CONSTRAINT IF EXISTS {_CONSTRAINT}")
    await conn.execute(
        f"ALTER TABLE llm_records ADD CONSTRAINT {_CONSTRAINT} CHECK ({check_sql()}) NOT VALID")
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    # The rebuilt NOT VALID check must be validated by the online step.
    await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    return True
