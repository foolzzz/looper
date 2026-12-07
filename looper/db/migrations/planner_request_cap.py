"""Let ``tasks.fail_kind`` say a task stopped at the Planner's model-request limit.

``fail_kind`` gains ``planner_request_cap``: the Planner's planning turns stopped at its ``max_turns`` limit after
their automatic continuations, so the task is ``stopped`` (not failed) and a restart resumes planning. The check is
rebuilt from the values it has now; see ``_widen_check``.
"""

from . import OnlineStep, _widen_check

name = "planner_request_cap"
order = pending_order = online_order = 2340
online = (OnlineStep(name, "planner_request_cap_online", validate=(
    ("tasks", "tasks_fail_kind_check"),
)),)

_ADD = ("planner_request_cap",)
_DDL = _widen_check.ddl("tasks", "fail_kind", "tasks_fail_kind_check", _ADD)
fresh_ddl = _DDL + "ALTER TABLE tasks VALIDATE CONSTRAINT tasks_fail_kind_check;\n"


async def pending(conn) -> bool:
    return await _widen_check.pending(conn, "tasks", "fail_kind", _ADD)


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    from .. import connection as legacy

    if await pending(conn):
        did_work = True
        await conn.execute(_DDL)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    elif await legacy._unvalidated(conn, name):
        did_work = True
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    return did_work
