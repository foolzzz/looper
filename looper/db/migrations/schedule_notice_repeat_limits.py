"""The 24-hour repeat limit on one schedule's chat messages.

``schedule_notice_pacing`` holds, per schedule and notice kind, when its last message reached the chat and how many
alert episodes were kept on the dashboard since: the state that throttles repeats, typed rather than parsed from
message text. ``schedule_notice_retries.suppressed`` marks an alert a product rule kept off the chat (the 24-hour
limit, or a stale alert while a failures alert is already open), so its recovery stays on the dashboard too.
"""

name = "schedule_notice_repeat_limits"
order = 2290
pending_order = 2290
fresh_ddl = """\
CREATE TABLE IF NOT EXISTS schedule_notice_pacing (
    schedule_id         TEXT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    -- 'run' is a per-run completion notice; the others are the alert families of schedule_notice_retries.
    kind                TEXT NOT NULL CHECK (kind IN ('run', 'failures', 'stale', 'deadline', 'overlap',
                                                      'check', 'skip')),
    last_chat_at        TIMESTAMPTZ NOT NULL,
    -- Alert episodes of this kind kept off the chat since the message at last_chat_at; the next push names it.
    suppressed_episodes INTEGER NOT NULL DEFAULT 0 CHECK (suppressed_episodes >= 0),
    PRIMARY KEY (schedule_id, kind)
);
ALTER TABLE schedule_notice_retries
    ADD COLUMN IF NOT EXISTS suppressed BOOLEAN NOT NULL DEFAULT false;
"""
rollback_ddl = (
    "ALTER TABLE schedule_notice_retries DROP COLUMN IF EXISTS suppressed; "
    "DROP TABLE IF EXISTS schedule_notice_pacing"
)


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() "
        "AND table_name = 'schedule_notice_pacing')")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
