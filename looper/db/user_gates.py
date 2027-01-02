"""A task's user gates (``task_user_gates``) and their discussions (``task_user_gate_messages``).

The Planner writes its gates with the steps they belong to (``plans.write``
calls ``write`` in the same transaction): a closed gate stays as it closed,
and a gate under discussion never goes back to open. The user's messages come
from the dashboard (``add_user_message``), which moves an open gate to
``discussing`` and stamps ``first_reply_at``; the Planner takes the ones its
turns have not had (``pending``, after ``delivered_through``). A message that
reaches a gate while the turn that closes it runs is no turn's: the close's
transaction makes it a supplement of the task (``via`` ``gate_late``), which
the Planner's next CHAT turn gets. Whether a gate waits for the user or for
the Planner is not stored: it waits for the Planner while one of the user's
messages is undelivered and no turn failed on it (``failed_through``). The
types and states are ``agents.user_gates``'s.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

import asyncpg

from .connection import get_pool
from .tasks import ACTIVE_STATUSES, STATUS_GROUPS, TaskGroup, task_group

WAITING = ("open", "discussing")
CLOSED = ("passed", "cancelled", "skipped")
# The supplement a message that reached a gate as it closed becomes.
LATE_VIA = "gate_late"


class AlreadyClaimed(Exception):
    """The action card was already handled (or expired) before the gate message could be written."""

_UPDATE = f"""
UPDATE task_user_gates
SET topic = $2, agenda = $3::jsonb, findings = $4,
    state = CASE WHEN $5 = 'open' AND state = 'discussing' THEN 'discussing'
                 ELSE $5 END,
    summary = $6::jsonb, resolution = $7, ended_by_user = $8,
    plan_change = $9::jsonb,
    purpose = CASE WHEN purpose <> 'discussion' THEN purpose
                   ELSE $17 END,
    delivered_through = GREATEST(delivered_through, $10),
    turns = GREATEST(turns, $11), failures = $14,
    failed_through = $15, failed_at = $16,
    opened_at = COALESCE(opened_at, $12),
    closed_at = COALESCE(closed_at, $13), updated_at = now()
WHERE step_id = $1 AND state NOT IN {CLOSED!r}
"""

_WRITE = f"""
INSERT INTO task_user_gates (step_id, task_id, topic, agenda, findings, state, summary, resolution, ended_by_user,
                             plan_change, delivered_through, turns, opened_at, closed_at, failures, failed_through,
                             failed_at, purpose)
VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7::jsonb, $8, $9, $10::jsonb, $11, $12, $13, $14, $15, $16, $17, $18)
ON CONFLICT (step_id) DO UPDATE
SET topic = EXCLUDED.topic, agenda = EXCLUDED.agenda, findings = EXCLUDED.findings,
    state = CASE WHEN EXCLUDED.state = 'open' AND task_user_gates.state = 'discussing' THEN 'discussing'
                 ELSE EXCLUDED.state END,
    summary = EXCLUDED.summary, resolution = EXCLUDED.resolution, ended_by_user = EXCLUDED.ended_by_user,
    plan_change = EXCLUDED.plan_change,
    purpose = CASE WHEN task_user_gates.purpose <> 'discussion' THEN task_user_gates.purpose
                   ELSE EXCLUDED.purpose END,
    delivered_through = GREATEST(task_user_gates.delivered_through, EXCLUDED.delivered_through),
    turns = GREATEST(task_user_gates.turns, EXCLUDED.turns), failures = EXCLUDED.failures,
    failed_through = EXCLUDED.failed_through, failed_at = EXCLUDED.failed_at,
    opened_at = COALESCE(task_user_gates.opened_at, EXCLUDED.opened_at),
    closed_at = COALESCE(task_user_gates.closed_at, EXCLUDED.closed_at), updated_at = now()
WHERE task_user_gates.state NOT IN {CLOSED!r}
"""

_ADD_MESSAGE = """
INSERT INTO task_user_gate_messages (step_id, task_id, role, kind, text, author, via, agenda_item, option, channel,
                                     chat, external_id, channel_id, from_operator, post_state)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, CASE WHEN $3 = 'user' THEN 'none' END)
RETURNING *
"""

# A gate's row with its step's label and place, whether one of the user's messages waits for the Planner (no turn
# failed on it), and how many no turn has taken since one failed on them.
_GATES = """
SELECT g.*, s.step_key, s.step_index, s.depends_on,
       EXISTS (SELECT 1 FROM task_user_gate_messages m WHERE m.step_id = g.step_id AND m.role = 'user'
               AND m.id > GREATEST(g.delivered_through, g.failed_through)) AS waiting_for_planner,
       (SELECT count(*) FROM task_user_gate_messages m WHERE m.step_id = g.step_id AND m.role = 'user'
        AND m.id > g.delivered_through AND m.id <= g.failed_through) AS not_delivered,
       (SELECT count(*) FROM task_user_gate_messages m WHERE m.step_id = g.step_id AND m.post_state = 'sent')
           AS posts_sent,
       (SELECT count(*) FROM task_user_gate_messages m WHERE m.step_id = g.step_id AND m.post_state = 'failed')
           AS posts_failed,
       (SELECT m.post_error FROM task_user_gate_messages m WHERE m.step_id = g.step_id AND m.post_state = 'failed'
        ORDER BY m.id DESC LIMIT 1) AS post_last_error
FROM task_user_gates g JOIN task_steps s ON s.id = g.step_id
"""
# The user's messages in a closed gate that no turn of the Planner had: they reached it while the turn that closed
# it ran.
_LATE = f"""
SELECT m.id, m.kind, m.text, m.agenda_item, m.option, m.from_operator, s.step_key
FROM task_user_gates g
JOIN task_user_gate_messages m ON m.step_id = g.step_id AND m.role = 'user' AND m.id > g.delivered_through
JOIN task_steps s ON s.id = g.step_id
WHERE g.step_id = $1 AND g.state IN {CLOSED!r}
ORDER BY m.id
"""


# A gate's row for the cross-task list: ``_GATES`` with its task, the task's project and the last message of the user's
# or the Planner's in its discussion (a reminder of Looper's is not one).
_LISTED_COLUMNS = """,
       t.status AS task_status, t.title, t.goal_id, left(t.requirement, 200) AS requirement, t.project_id,
       p.name AS project_name,
       (SELECT row_to_json(x) FROM (SELECT m.role, m.author, m.via, m.created_at FROM task_user_gate_messages m
                                    WHERE m.step_id = g.step_id AND m.role IN ('user','planner')
                                    ORDER BY m.id DESC LIMIT 1) x) AS last_message
"""
_LISTED = (_GATES.replace("\nFROM task_user_gates g", _LISTED_COLUMNS + "FROM task_user_gates g", 1)
           + "JOIN tasks t ON t.id = g.task_id\nLEFT JOIN projects p ON p.id = t.project_id\n")
_LISTED_ORDER = " ORDER BY COALESCE(g.opened_at, g.created_at) DESC, g.step_id DESC"
_ENDED_GROUPS = (TaskGroup.COMPLETED, TaskGroup.CANCELLED)


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, default=str)


def _gate(row: Mapping[str, Any]) -> dict[str, Any]:
    gate = dict(row)
    for name in ("agenda", "summary", "plan_change"):
        if isinstance(gate.get(name), str):
            gate[name] = json.loads(gate[name])
    gate["agenda"] = list(gate.get("agenda") or [])
    if "depends_on" in gate:
        gate["depends_on"] = list(gate.get("depends_on") or [])
    return gate


def _message_args(task_id: str, message: Mapping[str, Any]) -> tuple[Any, ...]:
    return (message["step_id"], task_id, message["role"], message["kind"], message.get("text") or "",
            message.get("author"), message.get("via") or "", message.get("agenda_item"), message.get("option"),
            message.get("channel"), message.get("chat"), message.get("external_id"), _message_channel_id(message),
            message.get("from_operator"))


def _message_channel_id(message: Mapping[str, Any]) -> str | None:
    if message.get("channel_id"):
        return message["channel_id"]
    return f"channel-{message['channel']}" if message.get("channel") else None


async def write(conn: asyncpg.Connection, task_id: str, gates: Sequence[Mapping[str, Any]],
                messages: Sequence[Mapping[str, Any]] = ()) -> None:
    """Write the Planner's ``gates`` (``agents.user_gates.Gate.row``) and add its ``messages`` (each ``step_id``,
    ``role``, ``kind``, ``text``), on ``conn`` in the caller's transaction, after the gates' steps. A closed gate's
    messages that no turn had become supplements of the task (``_keep_late``)."""
    if gates:
        existing = {
            row["step_id"]
            for row in await conn.fetch(
                "SELECT step_id FROM task_user_gates WHERE step_id = ANY($1::text[])",
                [gate["step_id"] for gate in gates],
            )
        }
        to_update = []
        to_insert = []
        for gate in gates:
            common = (
                gate["topic"], _json(gate.get("agenda") or []), gate.get("findings") or "",
                gate["state"], _json(gate.get("summary")), gate.get("resolution") or "",
                bool(gate.get("ended_by_user")), _json(gate.get("plan_change")),
                int(gate.get("delivered_through") or 0), int(gate.get("turns") or 0),
                gate.get("opened_at"), gate.get("closed_at"), int(gate.get("failures") or 0),
                int(gate.get("failed_through") or 0), gate.get("failed_at"),
                gate.get("purpose") or "discussion",
            )
            if gate["step_id"] in existing:
                to_update.append((gate["step_id"], *common))
            else:
                to_insert.append((gate["step_id"], task_id, *common))
        if to_update:
            await conn.executemany(_UPDATE, to_update)
        if to_insert:
            await conn.executemany(_WRITE, to_insert)
    if messages:
        await conn.executemany(_ADD_MESSAGE.replace("RETURNING *", ""), [_message_args(task_id, m) for m in messages])
    for gate in gates:
        if gate["state"] in CLOSED:
            await _keep_late(conn, task_id, gate["step_id"])
            from . import work_items as db_work_items

            target_status = "done" if gate["state"] == "passed" else "cancelled"
            await db_work_items.sync_source_closed_in_conn(
                conn,
                source_kind="user_gate",
                source_ref=gate["step_id"],
                target_status=target_status,
                note=f"user_gate closed with state={gate['state']}",
            )


def late_text(label: str, message: Mapping[str, Any]) -> str:
    """The supplement a message of the user's that reached gate ``label`` as it closed becomes; empty for one that
    says nothing (an end of the discussion without text)."""
    text = str(message.get("text") or "").strip()
    if message.get("option") and message.get("agenda_item") and text == message["option"]:
        text = f"chose \"{text}\" for {message['agenda_item']}"
    return f"Written in gate {label} as it closed: {text}" if text else ""


async def _keep_late(conn: asyncpg.Connection, task_id: str, step_id: str) -> None:
    """The user's messages in the closed gate on ``step_id`` that no turn had (they reached it while the turn that
    closed it ran): each one that says something becomes a supplement of the task, not yet delivered, with a note in
    the discussion, and the gate counts them delivered. The write that closed it locked its row
    (``add_user_message`` locks it too), so a message the user adds after this is refused: the gate no longer
    waits."""
    late = await conn.fetch(_LATE, step_id)
    if not late:
        return
    # Each keeps whether the operator wrote it (the untrusted fence).
    texts = [(text, row["from_operator"]) for row in late if (text := late_text(row["step_key"], row))]
    if texts:
        await conn.executemany(
            "INSERT INTO task_journal (task_id, step_id, kind, summary, via, from_operator) "
            "VALUES ($1, $2, 'supplement', $3, $4, $5)",
            [(task_id, step_id, text, LATE_VIA, from_operator) for text, from_operator in texts])
        await conn.execute(_ADD_MESSAGE.replace("RETURNING *", ""), *_message_args(task_id, {
            "step_id": step_id, "role": "looper", "kind": "late",
            "text": f"{len(texts)} message(s) reached this gate as it closed: the Planner gets them as a supplement "
                    "of the task."}))
    await conn.execute("UPDATE task_user_gates SET delivered_through = $2, updated_at = now() WHERE step_id = $1",
                       step_id, max(int(row["id"]) for row in late))


async def list_for_task(task_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None
                        ) -> list[dict[str, Any]]:
    """The task's gates in plan order, each with its step's ``step_key``, ``step_index`` and ``depends_on``,
    ``waiting_for_planner`` and ``not_delivered``."""
    pool = pool or get_pool()
    rows = await pool.fetch(_GATES + " WHERE g.task_id = $1 ORDER BY s.step_index, s.created_at", task_id)
    return [_gate(row) for row in rows]


async def get(task_id: str, label: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None
              ) -> dict[str, Any] | None:
    """The task's gate whose step is labelled ``label``; None when it has none."""
    pool = pool or get_pool()
    row = await pool.fetchrow(_GATES + " WHERE g.task_id = $1 AND s.step_key = $2", task_id, label)
    return _gate(row) if row else None


async def get_by_gate_id(gate_id: int, *, pool: asyncpg.Pool | asyncpg.Connection | None = None
                         ) -> dict[str, Any] | None:
    """The gate whose stable short id is ``gate_id``, with its task and chat routing columns; None when absent."""
    pool = pool or get_pool()
    row = await pool.fetchrow(
        _GATES.replace(
            "FROM task_user_gates g JOIN task_steps s ON s.id = g.step_id",
            ", p.name AS project_name, t.status AS task_status, t.title AS task_title, t.goal_id AS task_goal_id, "
            "t.requirement AS task_requirement, t.project_id, t.origin_channel_id, t.origin_thread, t.chat_id, "
            "t.chat_kind, t.chat_mention, t.chat_group, t.schedule_id, "
            "sc.notify_channel AS schedule_notify_channel, sc.notify_chat AS schedule_notify_chat, "
            "t.manager_id AS task_manager_id FROM task_user_gates g JOIN task_steps s ON s.id = g.step_id "
            "JOIN tasks t ON t.id = g.task_id LEFT JOIN projects p ON p.id = t.project_id "
            "LEFT JOIN schedules sc ON sc.id = t.schedule_id",
        )
        + " WHERE g.gate_id = $1",
        gate_id,
    )
    return _gate(row) if row else None


async def gate_state(step_id: str, *, pool: asyncpg.Pool | None = None) -> str | None:
    """The gate's current state; None when it no longer exists."""
    pool = pool or get_pool()
    return await pool.fetchval("SELECT state FROM task_user_gates WHERE step_id = $1", step_id)


async def is_waiting_for_planner(
    step_id: str,
    *,
    after_message_id: int | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Whether the gate has an undelivered user message waiting for the Planner.

    When ``after_message_id`` is provided, only checks for undelivered user replies
    created after that message ID (e.g. a reply arriving after a reminder was queued).
    """
    pool = pool or get_pool()
    if after_message_id is not None:
        val = await pool.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM task_user_gates g
                JOIN task_user_gate_messages m ON m.step_id = g.step_id
                WHERE g.step_id = $1
                  AND m.role = 'user'
                  AND m.id > $2
                  AND m.id > GREATEST(g.delivered_through, g.failed_through)
            )
            """,
            step_id,
            int(after_message_id),
        )
    else:
        val = await pool.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM task_user_gates g
                JOIN task_user_gate_messages m ON m.step_id = g.step_id
                WHERE g.step_id = $1
                  AND m.role = 'user'
                  AND m.id > GREATEST(g.delivered_through, g.failed_through)
            )
            """,
            step_id,
        )
    return bool(val)


async def pending(task_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[dict[str, Any]]:
    """The user's messages in the task's waiting gates that no turn of the Planner has had, oldest first."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT m.* FROM task_user_gate_messages m JOIN task_user_gates g ON g.step_id = m.step_id "
        "WHERE g.task_id = $1 AND g.state = ANY($2::text[]) AND m.role = 'user' AND m.id > g.delivered_through "
        "ORDER BY m.id", task_id, list(WAITING))
    return [dict(row) for row in rows]


async def answers(task_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[dict[str, Any]]:
    """The user's messages in all the task's gates (not the ends of a discussion), oldest first, each with its
    gate's ``step_key``."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT m.*, s.step_key FROM task_user_gate_messages m JOIN task_steps s ON s.id = m.step_id "
        "WHERE m.task_id = $1 AND m.role = 'user' AND m.kind = 'message' ORDER BY m.id", task_id)
    return [dict(row) for row in rows]


async def thread(step_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[dict[str, Any]]:
    """A gate's discussion, oldest first."""
    pool = pool or get_pool()
    rows = await pool.fetch("SELECT * FROM task_user_gate_messages WHERE step_id = $1 ORDER BY id", step_id)
    return [dict(row) for row in rows]


async def add_user_message_by_step_id_in_conn(
    conn: asyncpg.Connection,
    step_id: str,
    message: Mapping[str, Any],
) -> dict[str, Any]:
    """Lock the gate by ``step_id`` inside an existing transaction and append a user reply if still waiting.

    Returns a dict with ``status`` in ``{"added", "not_found", "task_completed", "closed"}``.
    """
    row = await conn.fetchrow(
        """
        SELECT g.step_id, g.task_id, g.state, s.step_key, t.status AS task_status
        FROM task_user_gates g
        JOIN task_steps s ON s.id = g.step_id
        JOIN tasks t ON t.id = g.task_id
        WHERE g.step_id = $1
        FOR UPDATE OF g
        """,
        step_id,
    )
    if row is None:
        return {"status": "not_found"}
    task_id = str(row["task_id"])
    step_key = str(row["step_key"])
    cur_state = str(row["state"])
    if task_group(row.get("task_status")) is TaskGroup.COMPLETED:
        return {
            "status": "task_completed",
            "task_id": task_id,
            "step_key": step_key,
            "gate_state": cur_state,
        }
    if cur_state not in WAITING:
        return {
            "status": "closed",
            "task_id": task_id,
            "step_key": step_key,
            "gate_state": cur_state,
        }
    await conn.execute(
        "UPDATE task_user_gates SET state = CASE WHEN state = 'open' THEN 'discussing' ELSE state END, "
        "first_reply_at = COALESCE(first_reply_at, now()), updated_at = now() "
        "WHERE step_id = $1",
        step_id,
    )
    added = await conn.fetchrow(
        _ADD_MESSAGE,
        *_message_args(task_id, {**message, "step_id": step_id, "role": "user"}),
    )
    gate = await get(task_id, step_key, pool=conn)
    return {
        "status": "added",
        "task_id": task_id,
        "step_key": step_key,
        "gate": gate,
        "message": dict(added),
    }


async def add_user_message(
    task_id: str, label: str, message: Mapping[str, Any], *, pool: asyncpg.Pool | None = None,
    claim_card: Callable[[asyncpg.Connection], Awaitable[Any]] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Add the user's ``message`` (``kind`` ``message`` or ``end``, ``text``, ``via`` and optionally ``author``,
    ``agenda_item``, ``option``, ``channel``, ``chat``, ``external_id``) to the gate labelled ``label``, when it
    waits for the user: an open one becomes ``discussing``, and its first message is stamped. Returns the gate
    (None: no such gate) and the message (None: the gate does not wait, so nothing was added).

    When ``claim_card`` is provided, it runs in the same transaction as the gate update and message insert so a
    failed write rolls back the card claim and a duplicate press raises ``AlreadyClaimed`` without writing twice."""
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "SELECT g.step_id FROM task_user_gates g JOIN task_steps s ON s.id = g.step_id "
            "WHERE g.task_id = $1 AND s.step_key = $2 FOR UPDATE OF g", task_id, label)
        if row is None:
            return None, None
        gate = await conn.fetchrow(
            "UPDATE task_user_gates SET state = CASE WHEN state = 'open' THEN 'discussing' ELSE state END, "
            "first_reply_at = COALESCE(first_reply_at, now()), updated_at = now() "
            "WHERE step_id = $1 AND state = ANY($2::text[]) RETURNING step_id", row["step_id"], list(WAITING))
        if gate is None:
            return await get(task_id, label, pool=conn), None
        if claim_card is not None and not await claim_card(conn):
            raise AlreadyClaimed()
        added = await conn.fetchrow(_ADD_MESSAGE, *_message_args(
            task_id, {**message, "step_id": row["step_id"], "role": "user"}))
        return await get(task_id, label, pool=conn), dict(added)


# The reminder backoff after a gate opens, as multiples of the project's ``gate_reminder_hours``: the first reminder
# after one interval, the second after two, the third after four, then no more. Each is anchored to the gate's open
# time, so the send times do not drift, and the gate stays in Needs you and the morning brief until it is answered.
REMINDER_BACKOFF_FACTORS = (1, 2, 4)
MAX_REMINDERS = len(REMINDER_BACKOFF_FACTORS)


async def due_reminders(*, pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """The gates that wait for the user (none of the user's messages waits for the Planner, but those a turn failed
    on), in a running task, whose project reminds (``gate_reminder_hours``, NULL 24, not 0), and whose next backoff
    point since the gate opened has passed: one interval, then two, then four, at most ``MAX_REMINDERS`` reminders."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        """
        SELECT g.*, s.step_key, t.project_id, COALESCE(p.gate_reminder_hours, 24) AS reminder_hours,
               g.opened_at AS quiet_since
        FROM task_user_gates g
        JOIN task_steps s ON s.id = g.step_id
        JOIN tasks t ON t.id = g.task_id
        LEFT JOIN projects p ON p.id = t.project_id
        WHERE g.state = ANY($1::text[]) AND t.status = ANY($2::text[]) AND t.completed_at IS NULL
          AND COALESCE(p.gate_reminder_hours, 24) > 0
          AND g.reminders < $3
          AND NOT EXISTS (SELECT 1 FROM task_user_gate_messages m WHERE m.step_id = g.step_id AND m.role = 'user'
                          AND m.id > GREATEST(g.delivered_through, g.failed_through))
          AND g.opened_at + make_interval(
                  hours => COALESCE(p.gate_reminder_hours, 24)
                  * CASE g.reminders WHEN 0 THEN 1 WHEN 1 THEN 2 ELSE 4 END) <= now()
        ORDER BY g.opened_at
        """,
        list(WAITING), list(ACTIVE_STATUSES), MAX_REMINDERS)
    return [_gate(row) for row in rows]


async def last_user_message_at(step_id: str, *, pool: asyncpg.Pool | None = None) -> datetime | None:
    """When the user last wrote in the gate on ``step_id``; None when they never did. The delivery layer's
    recent-reply rule reads it for a reminder that is no longer blocking."""
    pool = pool or get_pool()
    return await pool.fetchval(
        "SELECT max(created_at) FROM task_user_gate_messages WHERE step_id = $1 AND role = 'user'", step_id)


async def record_reminder(
    step_id: str,
    task_id: str,
    text: str,
    *,
    expected_reminders: int | None = None,
    pool: asyncpg.Pool | None = None,
) -> bool:
    """Atomically verify reminder eligibility under row lock, then note the reminder and bump its count.

    Returns ``True`` when the reminder was recorded, or ``False`` when the gate closed, a user reply
    arrived, the reminder count changed, or the backoff interval is no longer due.
    """
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        eligible = await conn.fetchrow(
            """
            SELECT g.step_id, g.reminders
            FROM task_user_gates g
            JOIN tasks t ON t.id = g.task_id
            LEFT JOIN projects p ON p.id = t.project_id
            WHERE g.step_id = $1
              AND g.task_id = $2
              AND g.state = ANY($3::text[])
              AND t.status = ANY($4::text[])
              AND t.completed_at IS NULL
              AND COALESCE(p.gate_reminder_hours, 24) > 0
              AND g.reminders < $5
              AND ($6::int IS NULL OR g.reminders = $6::int)
              AND NOT EXISTS (
                  SELECT 1 FROM task_user_gate_messages m
                  WHERE m.step_id = g.step_id
                    AND m.role = 'user'
                    AND m.id > GREATEST(g.delivered_through, g.failed_through)
              )
              AND g.opened_at + make_interval(
                      hours => COALESCE(p.gate_reminder_hours, 24)
                      * CASE g.reminders WHEN 0 THEN 1 WHEN 1 THEN 2 ELSE 4 END
                  ) <= now()
            FOR UPDATE OF g
            """,
            step_id,
            task_id,
            list(WAITING),
            list(ACTIVE_STATUSES),
            MAX_REMINDERS,
            expected_reminders,
        )
        if eligible is None:
            return False
        await conn.execute(
            _ADD_MESSAGE.replace("RETURNING *", ""),
            *_message_args(task_id, {"step_id": step_id, "role": "looper", "kind": "reminder", "text": text}),
        )
        await conn.execute(
            "UPDATE task_user_gates SET reminders = reminders + 1, last_reminded_at = now(), "
            "updated_at = now() WHERE step_id = $1",
            step_id,
        )
        return True


async def record_failure(
    step_id: str,
    task_id: str,
    *,
    failed_through: int,
    failed_at: datetime,
    build_message: Callable[[dict[str, Any]], Mapping[str, Any]],
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Atomically advance a waiting gate's failure counters and insert its error notice.

    Computes ``failures``, ``failed_through`` and ``failed_at`` inside one row-locking UPDATE
    statement guarded by the gate still being open/discussing, then builds and inserts the
    error notice from the returned state in the same transaction. Returns None without inserting
    any notice if the gate row does not exist or is already closed.
    """
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            f"UPDATE task_user_gates "
            f"SET state = CASE WHEN state = 'open' THEN 'discussing' ELSE state END, "
            f"    failures = CASE WHEN $2 <= failed_through THEN failures + 1 ELSE 1 END, "
            f"    failed_through = GREATEST(failed_through, $2), "
            f"    failed_at = GREATEST(COALESCE(failed_at, $3), $3), "
            f"    updated_at = now() "
            f"WHERE step_id = $1 AND state IN {WAITING!r} "
            f"RETURNING *",
            step_id, failed_through, failed_at,
        )
        if row is None:
            return None
        updated = _gate(row)
        message = build_message(updated)
        await conn.execute(_ADD_MESSAGE.replace("RETURNING *", ""), *_message_args(task_id, message))
        return updated


# --- Channels: what Looper posts of a gate's discussion, and the replies to it (agents/gate_courier, gate_routing) ---

# The messages of the Planner's and Looper's not yet handled, oldest first, each with its gate and its task: where
# the gate's chat is (the task's origin and recorded target), and what the message's text is made of.
_UNPOSTED = """
SELECT m.*, g.gate_id, g.state, g.topic, g.agenda, g.findings, g.summary, g.resolution, g.plan_change, g.opened_at,
       g.failures,
       (SELECT count(*) FROM task_user_gate_messages r WHERE r.step_id = m.step_id AND r.kind = 'reminder'
        AND r.id <= m.id) AS reminder_ordinal,
       s.step_key, t.status AS task_status, t.title, t.goal_id, t.requirement, t.origin_channel_id,
       t.chat_id AS task_chat_id, t.chat_kind, t.chat_mention, t.chat_group, t.schedule_id,
       sc.notify_channel AS schedule_notify_channel, sc.notify_chat AS schedule_notify_chat
FROM task_user_gate_messages m
JOIN task_user_gates g ON g.step_id = m.step_id
JOIN task_steps s ON s.id = m.step_id
JOIN tasks t ON t.id = m.task_id
LEFT JOIN schedules sc ON sc.id = t.schedule_id
WHERE m.post_state IS NULL AND (m.post_retry_at IS NULL OR m.post_retry_at <= now())
  AND NOT EXISTS (SELECT 1 FROM task_user_gate_messages e WHERE e.step_id = m.step_id AND e.post_state IS NULL
                  AND e.id < m.id AND e.post_retry_at > now())
ORDER BY m.id
LIMIT $1
"""


async def unposted(limit: int = 50, *, pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """The Planner's and Looper's messages no courier pass has handled, oldest first, with their gate and task: those
    whose next try is due, and none of a gate behind one of its messages that waits for its next try."""
    pool = pool or get_pool()
    return [_gate(row) for row in await pool.fetch(_UNPOSTED, limit)]


async def record_post(message_id: int, task_id: str, state: str, *, error: str | None = None,
                      channel: str | None = None, channel_id: str | None = None, chat: str | None = None,
                      external_ids: Sequence[str] = (),
                      pool: asyncpg.Pool | None = None) -> None:
    """Note what posting the message ``message_id`` did (``state``: ``sent``, ``failed`` with ``error``, or
    ``none``), with the channel messages it became in ``chat`` (a failed post may have sent some), in one
    transaction."""
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        if external_ids:
            bot = channel_id or (f"channel-{channel}" if channel else None)
            await conn.executemany(
                "INSERT INTO task_user_gate_posts (message_id, task_id, channel, channel_id, chat, external_id) "
                "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT DO NOTHING",
                [(message_id, task_id, channel, bot, chat, external_id) for external_id in external_ids])
        await conn.execute("UPDATE task_user_gate_messages SET post_state = $2, post_error = $3, "
                           "post_attempts = post_attempts + 1, post_retry_at = NULL WHERE id = $1",
                           message_id, state, error)


async def record_retry(message_id: int, error: str, retry_at: datetime, *,
                       pool: asyncpg.Pool | None = None) -> None:
    """Note a post of the message ``message_id`` that sent nothing and is tried again at ``retry_at``."""
    pool = pool or get_pool()
    await pool.execute("UPDATE task_user_gate_messages SET post_error = $2, post_attempts = post_attempts + 1, "
                       "post_retry_at = $3 WHERE id = $1 AND post_state IS NULL", message_id, error, retry_at)


async def first_post(step_id: str, channel_id: str, chat: str, *, pool: asyncpg.Pool | None = None) -> str | None:
    """The first channel message Looper sent for the gate on ``step_id`` to ``chat`` (its card, unless that failed);
    None when none was."""
    pool = pool or get_pool()
    return await pool.fetchval(
        "SELECT p.external_id FROM task_user_gate_posts p JOIN task_user_gate_messages m ON m.id = p.message_id "
        "WHERE m.step_id = $1 AND p.channel_id = $2 AND p.chat = $3 ORDER BY p.id LIMIT 1", step_id, channel_id, chat)


async def answered(step_id: str, before: int, *, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    """The user's latest message in the gate on ``step_id`` before the message ``before``: what a Planner's reply
    answers; None when there is none."""
    pool = pool or get_pool()
    row = await pool.fetchrow("SELECT * FROM task_user_gate_messages WHERE step_id = $1 AND role = 'user' AND id < $2 "
                              "ORDER BY id DESC LIMIT 1", step_id, before)
    return dict(row) if row else None


async def find_reference(channel: str, chat: str, external_ids: Sequence[str], *, channel_id: str,
                         pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    """The gate a channel message is about, as it replies to ``external_ids`` in ``chat`` of the bot ``channel_id``
    (of type ``channel``): a message Looper posted for the gate, or one of the user's in it. Lark's message ids are unique in the app, so a Lark one is found
    in any chat (Looper posts to a user's open_id, and the user's reply comes from their chat with the bot);
    Telegram's only within a chat. The gate's row with its step's label and its task's status; None for none."""
    pool = pool or get_pool()
    ids = [str(i) for i in external_ids if i]
    if not ids:
        return None
    row = await pool.fetchrow(
        """
        SELECT g.*, s.step_key, t.status AS task_status
        FROM task_user_gates g JOIN task_steps s ON s.id = g.step_id JOIN tasks t ON t.id = g.task_id
        WHERE g.step_id IN (
            SELECT m.step_id FROM task_user_gate_posts p JOIN task_user_gate_messages m ON m.id = p.message_id
            WHERE p.channel_id = $4 AND p.external_id = ANY($3::text[]) AND ($1 IN ('lark', 'lark_bot') OR p.chat = $2)
            UNION
            SELECT m.step_id FROM task_user_gate_messages m
            WHERE m.channel_id = $4 AND m.external_id = ANY($3::text[]) AND ($1 IN ('lark', 'lark_bot') OR m.chat = $2))
        ORDER BY g.opened_at DESC NULLS LAST
        LIMIT 1
        """, channel, chat, ids, channel_id)
    return _gate(row) if row else None


async def open_gates(limit: int, *, chat: tuple[str, str] | None = None, dashboard: bool = False,
                     manager_id: str | None = None, project_ids: Sequence[str] | None = None,
                     pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """The gates that wait for the user in the tasks not completed or cancelled (a stopped task's gate can still be
    answered: ``gate_service.post_message`` keeps the answer), the latest opened first, at most ``limit``, each with
    its step's label, its task's project, the chat its task came from (``origin_channel_id``, ``chat_id``,
    ``chat_kind``, ``chat_mention``, ``chat_group``, ``schedule_id``: ``gate_service.gate_chat``) and ``waiting_for_planner``.
    When ``chat`` is given (``(channel id, chat)``), filter before limiting; ``dashboard`` includes tasks from no channel; with
    ``manager_id``, only the gates of that Manager's tasks."""
    pool = pool or get_pool()
    where = ""
    args: list[Any] = [list(WAITING), [status for status, group in STATUS_GROUPS.items() if group in _ENDED_GROUPS],
                       limit]
    if manager_id is not None:
        args.append(manager_id)
        where = f" AND t.manager_id = ${len(args)}"
    if project_ids is not None:
        args.append(project_ids)
        where += f" AND t.project_id = ANY(${len(args)}::text[])"
    if chat is not None:
        from ..agents.message import CHANNEL_ID_PATTERN
        from ..agents.task_notice import TargetKind

        origins = [chat[0]]
        base = len(args)
        if chat[0] == "channel-web":
            where += (f" AND t.origin_channel_id = 'channel-web' AND "
                      f"(t.origin_thread = ${base + 1} OR (${base + 1} = 'session-main' AND t.origin_thread IS NULL))")
            args.append(chat[1])
        else:
            where += (f" AND ((t.schedule_id IS NULL AND t.origin_channel_id = ANY(${base + 1}::text[]) AND "
                      f"t.chat_id = ${base + 2} AND t.chat_id <> '' AND t.chat_kind = ANY(${base + 3}::text[])) OR "
                      f"(t.schedule_id IS NOT NULL AND 'channel-' || sc.notify_channel = ANY(${base + 1}::text[]) "
                      f"AND sc.notify_chat = ${base + 2}) OR (${base + 4}::boolean AND "
                      f"((t.schedule_id IS NOT NULL AND sc.notify_channel IS NULL) OR "
                      f"(t.schedule_id IS NULL AND NOT (COALESCE(t.origin_channel_id, '') ~ ${base + 5}::text)))))")
            args += [origins, chat[1], [kind.value for kind in TargetKind], dashboard, CHANNEL_ID_PATTERN]
    rows = await pool.fetch(
        _GATES.replace("FROM task_user_gates g JOIN task_steps s ON s.id = g.step_id",
                       ", p.name AS project_name, t.title AS task_title, t.goal_id AS task_goal_id, "
                       "t.requirement AS task_requirement, t.origin_channel_id, t.origin_thread, t.chat_id, t.chat_kind, t.chat_mention, t.chat_group, "
                       "t.schedule_id, sc.notify_channel AS schedule_notify_channel, sc.notify_chat AS schedule_notify_chat, "
                       "t.manager_id AS task_manager_id FROM task_user_gates g JOIN task_steps s ON s.id = g.step_id "
                       "JOIN tasks t ON t.id = g.task_id LEFT JOIN projects p ON p.id = t.project_id "
                       "LEFT JOIN schedules sc ON sc.id = t.schedule_id")
        + " WHERE g.state = ANY($1::text[]) AND NOT (t.status = ANY($2::text[]))" + where
        + " ORDER BY g.opened_at DESC NULLS LAST LIMIT $3", *args)
    return [_gate(row) for row in rows]


# --- The gates of all tasks (GET /api/gates) ---

def _listed(row: Mapping[str, Any]) -> dict[str, Any]:
    gate = _gate(row)
    if isinstance(gate.get("last_message"), str):
        gate["last_message"] = json.loads(gate["last_message"])
        if isinstance(gate["last_message"].get("created_at"), str):
            gate["last_message"]["created_at"] = datetime.fromisoformat(gate["last_message"]["created_at"])
    return gate


async def list_gates(*, state: str = "open", project_id: str | None = None, limit: int | None = None,
                     offset: int = 0, cursor: tuple[datetime, str] | None = None,
                     through: tuple[datetime, str] | None = None,
                     pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """The gates of all tasks, newest opened first, each with its task (``task_status``, ``title``, ``goal_id``,
    ``requirement``'s first 200 characters, ``project_id``, ``project_name``) and ``last_message`` (``role``,
    ``author``, ``via``, ``created_at``; None without one): ``state`` ``open`` (waiting, in a task not completed or
    cancelled), ``closed`` (passed, cancelled or skipped) or ``all``, in ``project_id`` when given. ``limit`` and
    ``offset`` page them (no ``limit``: all). ``cursor`` excludes newer rows; ``through`` includes the old last row's
    ordering boundary even if that gate has since closed."""
    pool = pool or get_pool()
    where, args = _listed_filter(state, project_id)
    for boundary, operator in ((cursor, "<"), (through, ">=")):
        if boundary is not None:
            where += f" AND (COALESCE(g.opened_at, g.created_at), g.step_id) {operator} (${len(args) + 1}, ${len(args) + 2})"
            args.extend(boundary)
    sql = _LISTED
    sql += f" WHERE {where}{_LISTED_ORDER}"
    if limit is not None:
        sql += f" LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}"
        args = [*args, limit, offset]
    return [_listed(row) for row in await pool.fetch(sql, *args)]


def _listed_filter(state: str, project_id: str | None) -> tuple[str, list[Any]]:
    args: list[Any] = []
    clauses = ["TRUE"]
    if project_id:
        args.append(project_id)
        clauses.append(f"t.project_id = ${len(args)}")
    if state == "open":
        args.append(list(WAITING))
        clauses.append(f"g.state = ANY(${len(args)}::text[])")
        args.append([status for status, group in STATUS_GROUPS.items() if group in _ENDED_GROUPS])
        clauses.append(f"NOT (t.status = ANY(${len(args)}::text[]))")
    elif state == "closed":
        args.append(list(CLOSED))
        clauses.append(f"g.state = ANY(${len(args)}::text[])")
    return " AND ".join(clauses), args


async def count_gates(*, project_id: str | None = None, pool: asyncpg.Pool | None = None) -> dict[str, int]:
    """How many gates are closed (passed, cancelled or skipped) and how many there are, in ``project_id`` when given."""
    pool = pool or get_pool()
    row = await pool.fetchrow(
        "SELECT count(*) FILTER (WHERE g.state = ANY($2::text[])) AS closed, count(*) AS \"all\" "
        "FROM task_user_gates g JOIN tasks t ON t.id = g.task_id WHERE ($1::text IS NULL OR t.project_id = $1)",
        project_id or None, list(CLOSED))
    return {"closed": int(row["closed"]), "all": int(row["all"])}
