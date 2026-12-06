"""How many of an answer's cards did not go out, on the same chat row as the delivered text."""
import asyncpg

name = "chat_message_cards_undelivered"
order = 2430
pending_order = 2430
fresh_ddl = "ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS cards_undelivered INTEGER;\n"


async def pending(conn: asyncpg.Connection) -> bool:
    from .. import connection

    return await connection._column_pending(conn, name, "chat_messages", "cards_undelivered")


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        await conn.execute(fresh_ddl)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return did_work
