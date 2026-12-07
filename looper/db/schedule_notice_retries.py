"""One episode of one alert kind of one schedule.

An episode opens and closes where the alert's switch flips (``flip``, in the flip's own transaction), wherever the
notice then goes. ``schedule_notice_episodes`` holds the latest episode number of each schedule and kind, and
whether it is open. The flip creates the episode's ``alert`` or ``recovery`` row; delivery writes that row's text
(``fill``), under the number the flip answered. A row without a due time is not sent. One
``UPDATE ... WHERE state = 'pending'`` is the claim: a second caller updates nothing and does not send.
A written notice a flip supersedes before any send gets its outbox row from the flip.
The flip, the claim and the settling of a send lock the episode counter, so they happen one at a time per kind.
A completion notice is not a row here.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator

import asyncpg

from . import schedules as db_schedules

Db = asyncpg.Pool | asyncpg.Connection

_TERMINAL = ("sent", "uncertain", "gave_up", "superseded", "dashboard")
# An unknown send queued again after a delivery outage. The mark is not a new state (the check constraint
# stays), and it is not a channel error: flip and the recovery claim treat this pending row differently from a
# refusal, which is still superseded when the schedule recovers. A later failure keeps this mark, so closing
# the episode does not supersede the row.
RESEND_MARK = "retry-unknown:"
# A marked resend that will not be tried again. Not a channel error: the recovery's supplement reads it.
FAILED_RESEND_MARK = "resend-failed:"


def resend_pending(error: str | None) -> bool:
    """Whether ``error`` is an unknown send that is waiting to go out again."""
    return bool(error) and error.startswith(RESEND_MARK)


def marked_error(error: str | None) -> str:
    body = error or ""
    return body if body.startswith(RESEND_MARK) else RESEND_MARK + body


def unmarked_error(error: str | None) -> str | None:
    if error and error.startswith(RESEND_MARK):
        return error[len(RESEND_MARK):] or None
    return error


def failed_resend(error: str | None) -> bool:
    """Whether ``error`` is a queued resend that ended without delivery."""
    return bool(error) and error.startswith(FAILED_RESEND_MARK)


def failed_resend_error(error: str | None) -> str:
    body = unmarked_error(error) or ""
    if body.startswith(FAILED_RESEND_MARK):
        return body
    return FAILED_RESEND_MARK + body


def _episode_shift(counter: Any | None, row: Any) -> tuple[bool, bool]:
    """``(a later episode replaced this row, this alert's own episode has closed)``."""
    if counter is None:
        return False, False
    newer = counter["episode"] > row["episode"]
    closed = row["role"] == "alert" and not counter["is_open"] and not newer
    return newer, closed


@asynccontextmanager
async def _transaction(db: Db) -> AsyncIterator[asyncpg.Connection]:
    if isinstance(db, asyncpg.Pool):
        async with db.acquire() as conn:
            async with conn.transaction():
                yield conn
    else:
        async with db.transaction():
            yield db


async def flip(db: Db, schedule_id: str, kind: str, *, opened: bool, now: datetime | None,
               failures: int | None = None) -> int:
    """Record that this kind's alert switched on (``opened``) or off, in the caller's transaction, and answer the
    episode number the notice belongs to.

    Switching on opens the next episode and supersedes every unclaimed row of the earlier ones. Switching off closes
    the open episode and supersedes its unclaimed alert. A superseded row whose text was written and that no send had
    tried is recorded in the outbox as ``dashboard``. A switch that finds no open episode to close (an alert
    started before this table existed) takes a new number, which has no alert row. The new row is ``pending`` with no
    due time: ``fill`` writes its text.
    """
    async with _transaction(db) as conn:
        await conn.execute(
            "INSERT INTO schedule_notice_episodes (schedule_id, kind, episode, is_open) VALUES ($1, $2, 0, false) "
            "ON CONFLICT (schedule_id, kind) DO NOTHING", schedule_id, kind)
        counter = await _lock_episode(conn, schedule_id, kind)
        episode = counter["episode"] + (1 if opened or not counter["is_open"] else 0)
        await conn.execute(
            "UPDATE schedule_notice_episodes SET episode = $3, is_open = $4 WHERE schedule_id = $1 AND kind = $2",
            schedule_id, kind, episode, opened)
        if opened:
            await _supersede(conn, "schedule_id = $1 AND kind = $2 AND episode < $3", (schedule_id, kind, episode),
                             "a new failure period started", now)
        else:
            await _supersede(conn, "schedule_id = $1 AND kind = $2 AND episode = $3 AND role = 'alert'",
                             (schedule_id, kind, episode), "the schedule recovered before this alert was sent", now,
                             keep_resend=True)
        await conn.execute(
            "INSERT INTO schedule_notice_retries (schedule_id, kind, episode, role, state, retries, failures, text, "
            "created_at, updated_at) VALUES ($1, $2, $3, $4, 'pending', 0, $5, '', "
            "COALESCE($6, clock_timestamp()), COALESCE($6, clock_timestamp()))",
            schedule_id, kind, episode, "alert" if opened else "recovery", failures, now)
        return episode


def outbox_kind(row: Any) -> str:
    """The ``schedule_notifications`` kind of a row's notice."""
    return f"{row['kind']}_{'alert' if row['role'] == 'alert' else 'recovered'}"


async def _supersede(conn: asyncpg.Connection, where: str, args: tuple[Any, ...], reason: str,
                     now: datetime | None, *, keep_resend: bool = False) -> None:
    """Supersede the ``pending`` rows matching ``where``, under the caller's episode lock.

    A written row (it has a due time) that no send had tried (no error) would otherwise leave no trace: record it.
    A tried one has its ``failed`` records, and ``fill``'s caller records one written after this.
    ``keep_resend`` leaves an unknown send that is already queued to go out again (the schedule recovered while
    that retry was still waiting). A new failure period still supersedes it.
    """
    waiting = f" AND COALESCE(error, '') NOT LIKE '{RESEND_MARK}%'" if keep_resend else ""
    rows = await conn.fetch(
        f"SELECT * FROM schedule_notice_retries WHERE {where} AND state = 'pending'{waiting} "
        "ORDER BY episode, role FOR UPDATE",
        *args)
    for row in rows:
        await conn.execute(
            "UPDATE schedule_notice_retries SET state = 'superseded', next_attempt_at = NULL, "
            "updated_at = COALESCE($2, clock_timestamp()), error = COALESCE(error, $3) WHERE id = $1",
            row["id"], now, reason)
        if row["next_attempt_at"] is not None and row["error"] is None:
            await db_schedules.insert_notification(
                conn, schedule_id=row["schedule_id"], run_id=row["run_id"], kind=outbox_kind(row),
                channel=row["channel"], chat=row["chat"], text=row["text"], status="dashboard", error=reason)


async def _lock_episode(conn: asyncpg.Connection, schedule_id: str, kind: str) -> Any | None:
    return await conn.fetchrow(
        "SELECT * FROM schedule_notice_episodes WHERE schedule_id = $1 AND kind = $2 FOR UPDATE", schedule_id, kind)


async def fill(db: Db, *, schedule_id: str, kind: str, episode: int, role: str, run_id: str | None, text: str,
               channel: str | None, chat: str | None, now: datetime, refusal: str | None,
               suppressed: bool = False) -> str | None:
    """Write the notice onto the row its flip created, and answer the row's state.

    A row still ``pending`` becomes due now. With ``refusal`` the notice does not go to a chat: the row settles as
    ``dashboard``, also when a later flip superseded it before this write, since the chat was never to get it. A row
    a later flip superseded otherwise keeps that state and is not sent. A recovery stores the plain
    text; its supplement is chosen when it is claimed. ``suppressed`` marks a notice a product rule kept off the
    chat (the repeat limit or an open failures alert), so the row's recovery is kept on the dashboard too. None when
    the row is gone with its schedule.
    """
    async with _transaction(db) as conn:
        await _lock_episode(conn, schedule_id, kind)
        row = await conn.fetchrow(
            "SELECT * FROM schedule_notice_retries WHERE schedule_id = $1 AND kind = $2 AND episode = $3 "
            "AND role = $4 FOR UPDATE", schedule_id, kind, episode, role)
        if row is None:
            return None
        state, due_at, error = row["state"], row["next_attempt_at"], row["error"]
        if refusal is not None and state in ("pending", "superseded"):
            state, due_at, error = "dashboard", None, refusal
        elif state == "pending":
            due_at = now
        await conn.execute(
            "UPDATE schedule_notice_retries SET state = $2, next_attempt_at = $3, error = $4, run_id = $5, "
            "text = $6, channel = $7, chat = $8, updated_at = $9, suppressed = $10, "
            "created_at = CASE WHEN role = 'recovery' THEN $9 ELSE created_at END WHERE id = $1",
            row["id"], state, due_at, error, run_id, text, channel, chat, now, suppressed)
        return state


async def due(conn: Db, now: datetime) -> list[Any]:
    """Due ``pending`` rows, alerts before recoveries, so one pass finishes an alert before claiming its recovery."""
    return await conn.fetch(
        "SELECT * FROM schedule_notice_retries WHERE state = 'pending' AND next_attempt_at <= $1 "
        "ORDER BY role, id", now)


async def claim_for_send(db: Db, retry_id: int, now: datetime, *, channel: str,
                         chat: str) -> tuple[Any, Any | None] | None:
    """Move a due ``pending`` row to ``sending``. None when it is no longer claimable.

    ``channel`` and ``chat`` are where this send goes: the claim writes them onto the row, over the target the text
    was written for, so a send that gives no result is recorded under them.

    The first claim does not count a retry. A later one does, once a previous attempt has failed. A recovery whose
    alert has not settled stays ``pending`` and is not counted: the next pass tries again. An alert that is
    ``pending`` only because an unknown send is queued to go out again does not block that recovery. ``sending``
    still does. The returned alert row, when there is one, is read under the same lock, so the supplement matches it.
    """
    async with _transaction(db) as conn:
        row = await conn.fetchrow("SELECT * FROM schedule_notice_retries WHERE id = $1", retry_id)
        if row is None:
            return None
        await _lock_episode(conn, row["schedule_id"], row["kind"])
        row = await conn.fetchrow("SELECT * FROM schedule_notice_retries WHERE id = $1 FOR UPDATE", retry_id)
        if row is None or row["state"] != "pending":
            return None
        alert = None
        if row["role"] == "recovery":
            alert = await conn.fetchrow(
                "SELECT * FROM schedule_notice_retries WHERE schedule_id = $1 AND kind = $2 AND episode = $3 "
                "AND role = 'alert' FOR UPDATE", row["schedule_id"], row["kind"], row["episode"])
            if alert is not None and alert["state"] not in _TERMINAL:
                if not (alert["state"] == "pending" and resend_pending(alert["error"])):
                    return None
        retries = row["retries"] + (1 if row["retries"] or row["error"] is not None else 0)
        claimed = await conn.fetchrow(
            "UPDATE schedule_notice_retries SET state = 'sending', retries = $2, next_attempt_at = NULL, "
            "updated_at = $3, channel = $4, chat = $5 "
            "WHERE id = $1 AND state = 'pending' AND next_attempt_at <= $3 RETURNING *",
            retry_id, retries, now, channel, chat)
        if claimed is None:
            return None
        return claimed, alert


async def finish_send(db: Db, retry_id: int, *, outcome: str, error: str | None, now: datetime,
                      rejected_state: str, rejected_at: datetime | None) -> str:
    """Settle a ``sending`` row. A missing row was deleted with its schedule and is ``superseded``.

    ``sent`` lands as ``sent``. ``unknown`` lands as ``uncertain``, unless the caller asked for the refusal backoff
    (``rejected_state`` ``pending`` or ``gave_up``): then it follows a refusal, and a ``pending`` one keeps
    ``RESEND_MARK`` on its error so a recovery can tell it is still going out. A later episode supersedes that
    retry. An alert whose own episode has closed is superseded too, except a row already marked for resend:
    that one stays ``pending`` on the backoff, and when the caller is no longer asking for another try it lands
    ``gave_up`` (not delivered), not ``superseded``. A plain unknown stays ``uncertain``.
    """
    async with _transaction(db) as conn:
        row = await conn.fetchrow("SELECT * FROM schedule_notice_retries WHERE id = $1", retry_id)
        if row is None:
            return "superseded"
        counter = await _lock_episode(conn, row["schedule_id"], row["kind"])
        row = await conn.fetchrow("SELECT * FROM schedule_notice_retries WHERE id = $1 FOR UPDATE", retry_id)
        if row is None:
            return "superseded"
        if row["state"] != "sending":
            return row["state"]
        newer, closed = _episode_shift(counter, row)
        marked = resend_pending(row["error"])
        if outcome == "sent":
            state, nxt, err = "sent", None, None
        elif marked and not newer:
            # Closing the episode does not drop a resend the recovery already described as going out.
            if rejected_state == "pending":
                state, nxt, err = "pending", rejected_at, marked_error(error)
            elif closed:
                state, nxt, err = "gave_up", None, failed_resend_error(error)
            else:
                state, nxt, err = rejected_state, rejected_at, error
        elif outcome == "unknown" and rejected_state == "uncertain":
            state, nxt, err = "uncertain", None, error
        elif newer or closed:
            state, nxt, err = "superseded", None, error
        elif outcome == "unknown" and rejected_state == "pending":
            state, nxt, err = "pending", rejected_at, marked_error(error)
        else:
            state, nxt, err = rejected_state, rejected_at, error
        await conn.execute(
            "UPDATE schedule_notice_retries SET state = $2, error = $3, next_attempt_at = $4, updated_at = $5 "
            "WHERE id = $1", retry_id, state, err, nxt, now)
        return state


async def give_up(conn: Db, retry_id: int, now: datetime, error: str) -> bool:
    """Stop a ``pending`` retry without sending. False when it was no longer pending, including when it was deleted."""
    return await conn.fetchrow(
        "UPDATE schedule_notice_retries SET state = 'gave_up', next_attempt_at = NULL, error = $3, updated_at = $2 "
        "WHERE id = $1 AND state = 'pending' RETURNING id", retry_id, now, error) is not None


async def settle_if_sending(conn: Db, retry_id: int, *, state: str, error: str, now: datetime) -> Any | None:
    """Settle a claim that is still ``sending`` and answer its row. None when that send already finished or the row
    is gone."""
    return await conn.fetchrow(
        "UPDATE schedule_notice_retries SET state = $2, next_attempt_at = NULL, error = $3, updated_at = $4 "
        "WHERE id = $1 AND state = 'sending' RETURNING *", retry_id, state, error, now)


async def note_failure_count(conn: Db, schedule_id: str, failures: int) -> None:
    """The open failure alert's count is the streak at the latest failure, not the count when it was opened."""
    await conn.execute(
        "UPDATE schedule_notice_retries r SET failures = $2 FROM schedule_notice_episodes e "
        "WHERE e.schedule_id = $1 AND e.kind = 'failures' AND e.is_open AND r.schedule_id = e.schedule_id "
        "AND r.kind = e.kind AND r.episode = e.episode AND r.role = 'alert' "
        "AND (r.failures IS NULL OR r.failures < $2)", schedule_id, failures)


async def settle_stopped(conn: Db, now: datetime, error: str) -> list[Any]:
    """A claim left ``sending`` did not finish. It may have gone: uncertain, and never sent again. Answers those rows.

    ``pending`` stays pending. A recovery that was waiting can still name the alert, which may not have been
    delivered.
    """
    return await conn.fetch(
        "UPDATE schedule_notice_retries SET state = 'uncertain', next_attempt_at = NULL, error = $2, updated_at = $1 "
        "WHERE state = 'sending' RETURNING *", now, error)


async def prune_settled(conn: Db, before: datetime, limit: int) -> None:
    """Drop settled retry rows older than ``before``. ``pending`` and ``sending`` stay, and so do the rows of each
    kind's latest episode: its recovery still reads its alert."""
    await conn.execute(
        "DELETE FROM schedule_notice_retries WHERE id IN (SELECT r.id FROM schedule_notice_retries r "
        "WHERE r.state = ANY($3::text[]) AND r.created_at < $1 AND NOT EXISTS ("
        "SELECT 1 FROM schedule_notice_episodes e WHERE e.schedule_id = r.schedule_id AND e.kind = r.kind "
        "AND e.episode = r.episode) LIMIT $2)", before, limit, list(_TERMINAL))
