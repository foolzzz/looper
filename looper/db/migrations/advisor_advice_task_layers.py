"""Let advisor and advice_check store a task choice and a Planner's initial choice."""

from . import OnlineStep, _widen_check

name = "advisor_advice_task_layers"
order = pending_order = online_order = 2520
_ADD = ("advisor", "advice_check")
_CHECKS = (
    ("task_profile_overrides", "role", "task_profile_overrides_role_check"),
    ("task_planner_profiles", "role", "task_planner_profiles_role_check"),
)


async def statements(conn):
    return [_widen_check.ddl(table, column, constraint, _ADD)
            for table, column, constraint in _CHECKS
            if await _widen_check.pending(conn, table, column, _ADD)]


async def pending(conn):
    return bool(await statements(conn))


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if ddl := await statements(conn):
        did_work = True
        for statement in ddl:
            await conn.execute(statement)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    return did_work


online = (OnlineStep(name, "advisor_advice_task_layers_online", validate=tuple(
    (table, constraint) for table, _, constraint in _CHECKS)),)
fresh_ddl = "\n".join(
    _widen_check.ddl(table, column, constraint, _ADD) +
    f"ALTER TABLE {table} VALIDATE CONSTRAINT {constraint};"
    for table, column, constraint in _CHECKS)
