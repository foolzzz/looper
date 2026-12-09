"""The "needs you" acknowledgements (``attention_acks``): the operator's "got it" on one item of the summary.

A row is reminder-layer state only. It holds what the item looked like when it was acknowledged (``fingerprint``) so
the summary can tell when it must show again, and never a status of its source. An undo writes ``undone_at`` and keeps
the row for the audit until housekeeping removes it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

import asyncpg

from .connection import get_pool

Db = asyncpg.Pool | asyncpg.Connection

RETENTION = timedelta(days=30)
_COLUMNS = "item_key, kind, fingerprint, title, acked_at, operator, via, batch_id, filter, undone_at, missing_since"


def _row(record: asyncpg.Record) -> dict[str, Any]:
    row = dict(record)
    for column in ("fingerprint", "filter"):
        if isinstance(row[column], str):
            row[column] = json.loads(row[column])
    return row


async def active(*, kinds: Sequence[str] | None = None, db: Db | None = None) -> list[dict[str, Any]]:
    """The acknowledgements that are not undone, of ``kinds`` (all when None)."""
    rows = await (db or get_pool()).fetch(
        f"SELECT {_COLUMNS} FROM attention_acks WHERE undone_at IS NULL AND ($1::text[] IS NULL OR kind = ANY($1))",
        None if kinds is None else list(kinds))
    return [_row(row) for row in rows]


async def active_for_schedule(schedule_id: str, *, db: Db | None = None) -> dict[str, Any] | None:
    row = await (db or get_pool()).fetchrow(
        f"SELECT {_COLUMNS} FROM attention_acks WHERE item_key = $1 AND undone_at IS NULL", f"schedule:{schedule_id}")
    return None if row is None else _row(row)


async def upsert(rows: Sequence[Mapping[str, Any]], *, db: Db | None = None) -> None:
    """Write each acknowledgement; one already there (undone or not) is overwritten by the new one."""
    await (db or get_pool()).executemany(
        "INSERT INTO attention_acks (item_key, kind, fingerprint, title, acked_at, operator, via, batch_id, filter) "
        "VALUES ($1, $2, $3::jsonb, $4, $5, $6, $7, $8, $9::jsonb) "
        "ON CONFLICT (item_key) DO UPDATE SET kind = EXCLUDED.kind, fingerprint = EXCLUDED.fingerprint, "
        "title = EXCLUDED.title, acked_at = EXCLUDED.acked_at, operator = EXCLUDED.operator, via = EXCLUDED.via, "
        "batch_id = EXCLUDED.batch_id, filter = EXCLUDED.filter, undone_at = NULL, missing_since = NULL",
        [(row["item_key"], row["kind"], json.dumps(row["fingerprint"]), row["title"], row["acked_at"], row["operator"],
          row["via"], row["batch_id"], None if row["filter"] is None else json.dumps(row["filter"])) for row in rows])


async def latest_batch(*, db: Db | None = None) -> str | None:
    """The batch of the most recent live acknowledgement that is not undone."""
    return await (db or get_pool()).fetchval(
        "SELECT batch_id FROM attention_acks WHERE undone_at IS NULL AND missing_since IS NULL "
        "ORDER BY acked_at DESC, item_key LIMIT 1")


async def undo(*, keys: Sequence[str] | None, batch_id: str | None, now: datetime,
               db: Db | None = None) -> list[dict[str, Any]]:
    """Mark the matching live acknowledgements undone; returns the rows it changed (the items show again)."""
    rows = await (db or get_pool()).fetch(
        f"UPDATE attention_acks SET undone_at = $3 WHERE undone_at IS NULL AND missing_since IS NULL "
        f"AND (item_key = ANY($1::text[]) OR batch_id = $2) RETURNING {_COLUMNS}",
        list(keys or []), batch_id, now)
    return [_row(row) for row in rows]


async def last_failed_runs(schedule_ids: Sequence[str], statuses: Sequence[str], *,
                           db: Db | None = None) -> dict[str, str]:
    """The newest run of each schedule that ended in one of ``statuses``."""
    if not schedule_ids:
        return {}
    rows = await (db or get_pool()).fetch(
        "SELECT DISTINCT ON (schedule_id) schedule_id, id FROM schedule_runs "
        "WHERE schedule_id = ANY($1::text[]) AND status = ANY($2::text[]) ORDER BY schedule_id, created_at DESC, id DESC",
        list(schedule_ids), list(statuses))
    return {row["schedule_id"]: row["id"] for row in rows}


async def sweep(kind: str, present: Sequence[str], now: datetime, *, db: Db | None = None) -> None:
    """Note, for one kind, which acknowledged items its source no longer lists (``missing_since``) and clear the
    note on those it lists again."""
    db = db or get_pool()
    await db.execute("UPDATE attention_acks SET missing_since = NULL "
                     "WHERE kind = $1 AND missing_since IS NOT NULL AND item_key = ANY($2::text[])", kind, list(present))
    await db.execute("UPDATE attention_acks SET missing_since = $3 "
                     "WHERE kind = $1 AND missing_since IS NULL AND NOT (item_key = ANY($2::text[]))",
                     kind, list(present), now)


async def purge(now: datetime, *, db: Db | None = None) -> int:
    """Delete what has been undone, or has gone from its source, for ``RETENTION``."""
    cutoff = now - RETENTION
    tag = await (db or get_pool()).execute(
        "DELETE FROM attention_acks WHERE undone_at < $1 OR missing_since < $1", cutoff)
    return int(tag.rsplit(" ", 1)[-1])
