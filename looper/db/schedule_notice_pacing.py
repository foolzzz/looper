"""The 24-hour repeat limit on one schedule's chat messages.

One row per schedule and notice kind records when its last message reached the chat (``last_chat_at``) and how many
alert episodes were kept on the dashboard since (``suppressed_episodes``). An alert episode whose family already
reached the chat within the window stays on the dashboard, as does its recovery; the first episode after the window
goes to the chat again and is named as the nth episode of the period. The state lives here, typed; nothing is parsed
from message text. A per-run completion notice (kind ``run``) shares the window but has no episodes, so it only reads
and writes ``last_chat_at``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import asyncpg

Db = asyncpg.Pool | asyncpg.Connection

# One chat message per schedule and kind in this window; the rest stay on the dashboard.
CHAT_PUSH_WINDOW = timedelta(hours=24)


async def get(conn: Db, schedule_id: str, kind: str) -> dict[str, Any] | None:
    """The pacing row of one schedule and kind, or None when it has never reached the chat."""
    row = await conn.fetchrow(
        "SELECT * FROM schedule_notice_pacing WHERE schedule_id = $1 AND kind = $2", schedule_id, kind)
    return dict(row) if row is not None else None


def within_window(row: Mapping[str, Any] | None, now: datetime) -> bool:
    """Whether a chat push of this kind is still inside the repeat window of its last one."""
    return row is not None and now - row["last_chat_at"] < CHAT_PUSH_WINDOW


async def record_push(conn: Db, schedule_id: str, kind: str, now: datetime) -> None:
    """Note a message of this kind that reached the chat: the window restarts and the suppressed count clears.

    A schedule deleted while the send was in flight has nothing left to pace, so the missing row is not an error."""
    try:
        await conn.execute(
            "INSERT INTO schedule_notice_pacing (schedule_id, kind, last_chat_at, suppressed_episodes) "
            "VALUES ($1, $2, $3, 0) ON CONFLICT (schedule_id, kind) DO UPDATE "
            "SET last_chat_at = EXCLUDED.last_chat_at, suppressed_episodes = 0", schedule_id, kind, now)
    except asyncpg.ForeignKeyViolationError:
        return


async def record_suppression(conn: Db, schedule_id: str, kind: str) -> None:
    """Count one alert episode kept off the chat inside the window. A row only exists after a first chat push."""
    await conn.execute(
        "UPDATE schedule_notice_pacing SET suppressed_episodes = suppressed_episodes + 1 "
        "WHERE schedule_id = $1 AND kind = $2", schedule_id, kind)
