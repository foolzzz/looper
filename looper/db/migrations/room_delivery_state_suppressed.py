"""Widen ``room_messages.delivery_state`` to include ``'suppressed'`` for intentional anti-ping-pong suppression.

Expected quiet suppression (``wake_idle=False``) is separated from real delivery failures (``'ignored'``)
so collaboration metrics and alert badges only surface genuine dropped mentions.
"""

from . import OnlineStep, _widen_check

name = "room_delivery_state_suppressed"
order = 2990  # after session_prompt_snapshots (2980)
pending_order = 2990
online_order = 2990
online = (
    OnlineStep(
        name,
        "room_delivery_state_suppressed_online",
        validate=(("room_messages", "room_messages_delivery_state_check"),),
    ),
)

_ADD = ("suppressed",)
_DDL = _widen_check.ddl("room_messages", "delivery_state", "room_messages_delivery_state_check", _ADD)
fresh_ddl = _DDL + "ALTER TABLE room_messages VALIDATE CONSTRAINT room_messages_delivery_state_check;\n"


async def pending(conn) -> bool:
    return await _widen_check.pending(conn, "room_messages", "delivery_state", _ADD)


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
