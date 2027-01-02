"""A task's changes once it exists: supplements and requirement edits, and whether its Planner has had each.

- A **supplement** is what the user added to a running task (a ``task_journal``
  entry of kind ``supplement``): sent to the Planner on the Chat page, or
  passed on by the Manager. Supplements are only added, never changed.
- A **requirement edit** replaces ``tasks.requirement`` and keeps every text it
  had (``task_requirement_versions``; version 1 is the text the task was
  created with, written with the first edit).

``delivered_at`` is when the task's Planner had the change in a turn; until
then the change is pending (``pending``) and the Planner's next turn gives it,
also after a failed turn or a restart (``mark_delivered`` runs only once the
turn's reply is done). A task without a Planner yet plans the latest text, so
its edits are delivered at once.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg

from .connection import get_pool

SUPPLEMENT = "supplement"


class RequirementChanged(Exception):
    """A conditional edit lost to a newer requirement; no task or version was written."""

    def __init__(self, current_version: int) -> None:
        super().__init__("the requirement changed elsewhere; reload it before saving")
        self.current_version = current_version


class TaskNotEditable(Exception):
    """The task reached a non-editable status before the edit lock was acquired."""

    def __init__(self, status: str) -> None:
        super().__init__(f"the task is {status}: only a task that has not ended can change")
        self.status = status


@dataclass(frozen=True)
class RequirementEditOutcome:
    """Authoritative result of ``edit_requirement`` computed under the task row lock."""

    version: int
    delivered: bool
    status: str | None = None
    coordinator_mode: str | None = None
    coordinator_session_key: str | None = None
    run_no: int | None = None


@dataclass(frozen=True)
class Supplement:
    id: int
    text: str
    via: str
    created_at: datetime | None = None
    from_operator: bool | None = None  # whether the operator gave it in their own turn (None: not known)


@dataclass(frozen=True)
class RequirementEdit:
    """The latest version of an edited requirement its Planner has not had, and the version before the first such
    edit, which the Planner had."""

    version: int
    text: str
    before_version: int
    before_text: str


@dataclass(frozen=True)
class TaskChanges:
    """A task's changes its Planner has not had in a turn yet, oldest first."""

    supplements: tuple[Supplement, ...] = ()
    requirement: RequirementEdit | None = None

    @property
    def empty(self) -> bool:
        return not self.supplements and self.requirement is None


async def add_supplement(
    task_id: str, text: str, *, via: str, delivered: bool = False, from_operator: bool | None = None,
    pool: asyncpg.Pool | None = None,
) -> int:
    """Add a supplement to ``task_id``, not yet delivered to its Planner unless ``delivered`` (a note for the record
    that the Planner needs no turn for, such as a rename); its journal id."""
    pool = pool or get_pool()
    return await pool.fetchval(
        "INSERT INTO task_journal (task_id, step_id, kind, summary, via, delivered_at, from_operator) "
        "VALUES ($1, '', $2, $3, $4, CASE WHEN $5 THEN now() END, $6) RETURNING id",
        task_id, SUPPLEMENT, text, via, delivered, from_operator,
    )


async def edit_requirement(
    task_id: str, text: str, *, via: str, delivered: bool, expected_version: int | None = None,
    editable_statuses: tuple[str, ...] | frozenset[str] | None = None,
    unstarted_statuses: tuple[str, ...] | frozenset[str] | None = None,
    return_outcome: bool = False,
    pool: asyncpg.Pool | None = None,
) -> int | RequirementEditOutcome | None:
    """Make ``text`` the task's requirement and keep the old one; the new version's number (or a
    ``RequirementEditOutcome`` when ``return_outcome=True``), or None when there is no such task.
    The first edit also writes version 1, the text the task had. When ``unstarted_statuses`` is
    provided, ``delivered`` is honored only while the task is still in ``unstarted_statuses``
    under the row lock; once started, the edit stays undelivered until consumed."""
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        current = await conn.fetchrow(
            "SELECT requirement, created_at, status, coordinator_mode, coordinator_session_key, run_no "
            "FROM tasks WHERE id = $1 FOR UPDATE",
            task_id,
        )
        if current is None:
            return None
        current_status = current["status"] if "status" in current else None
        if editable_statuses is not None and current_status is not None and current_status not in editable_statuses:
            raise TaskNotEditable(str(current_status))
        if unstarted_statuses is None or current_status is None:
            effective_delivered = bool(delivered)
        else:
            effective_delivered = bool(delivered) if current_status in unstarted_statuses else False
        latest = await conn.fetchval(
            "SELECT max(version) FROM task_requirement_versions WHERE task_id = $1", task_id)
        # The task lock serializes the check with every requirement write, including the first edit.
        if expected_version is not None:
            if expected_version != (latest or 1):
                raise RequirementChanged(latest or 1)
            if text == current["requirement"]:
                raise ValueError("the requirement is unchanged")
        if latest is None:
            await conn.execute(
                "INSERT INTO task_requirement_versions (task_id, version, text, via, created_at, delivered_at) "
                "VALUES ($1, 1, $2, 'created', $3, $3)", task_id, current["requirement"], current["created_at"])
            latest = 1
        version = latest + 1
        await conn.execute(
            "INSERT INTO task_requirement_versions (task_id, version, text, via, delivered_at) "
            "VALUES ($1, $2, $3, $4, CASE WHEN $5 THEN now() END)", task_id, version, text, via, effective_delivered)
        await conn.execute("UPDATE tasks SET requirement = $2, updated_at = now() WHERE id = $1", task_id, text)
    if return_outcome:
        return RequirementEditOutcome(
            version=version,
            delivered=effective_delivered,
            status=str(current_status) if current_status is not None else None,
            coordinator_mode=(str(current["coordinator_mode"]) if "coordinator_mode" in current and current["coordinator_mode"] is not None else None),
            coordinator_session_key=(str(current["coordinator_session_key"]) if "coordinator_session_key" in current and current["coordinator_session_key"] is not None else None),
            run_no=(int(current["run_no"]) if "run_no" in current and current["run_no"] is not None else None),
        )
    return version


async def pending(task_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> TaskChanges:
    """The task's changes its Planner has not had yet."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT id, summary, via, created_at, from_operator FROM task_journal "
        "WHERE task_id = $1 AND kind = $2 AND delivered_at IS NULL ORDER BY id", task_id, SUPPLEMENT)
    versions = await pool.fetch(
        "SELECT version, text, delivered_at FROM task_requirement_versions WHERE task_id = $1 ORDER BY version",
        task_id)
    requirement = None
    undelivered = [row for row in versions if row["delivered_at"] is None]
    if undelivered:
        first = undelivered[0]["version"]
        before = next((row for row in reversed(versions) if row["version"] < first), versions[0])
        latest = undelivered[-1]
        requirement = RequirementEdit(latest["version"], latest["text"], before["version"], before["text"])
    return TaskChanges(
        tuple(Supplement(row["id"], row["summary"], row["via"], row["created_at"], row["from_operator"])
              for row in rows), requirement)


async def supplements(task_id: str, *, limit: int, pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """The task's latest ``limit`` supplements, delivered or not, oldest first: ``summary`` and ``via``."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT summary, via FROM (SELECT id, summary, via FROM task_journal WHERE task_id = $1 AND kind = $2 "
        "ORDER BY id DESC LIMIT $3) latest ORDER BY id", task_id, SUPPLEMENT, limit)
    return [dict(row) for row in rows]


async def versions(task_id: str, *, pool: asyncpg.Pool | None = None) -> tuple[int, int]:
    """What changes when the user changes the task: its latest requirement version (0 before any edit) and its
    latest supplement's journal id (0 for none)."""
    pool = pool or get_pool()
    row = await pool.fetchrow(
        "SELECT COALESCE((SELECT max(version) FROM task_requirement_versions WHERE task_id = $1), 0) AS requirement, "
        "COALESCE((SELECT max(id) FROM task_journal WHERE task_id = $1 AND kind = $2), 0) AS supplement",
        task_id, SUPPLEMENT)
    return int(row["requirement"]), int(row["supplement"])


async def mark_delivered(
    task_id: str, changes: TaskChanges, *, pool: asyncpg.Pool | None = None,
) -> None:
    """Record that the task's Planner had ``changes`` in a turn (a later change stays pending)."""
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        if changes.supplements:
            await conn.execute(
                "UPDATE task_journal SET delivered_at = now() WHERE task_id = $1 AND id = ANY($2::bigint[]) "
                "AND delivered_at IS NULL", task_id, [s.id for s in changes.supplements])
        if changes.requirement is not None:
            await conn.execute(
                "UPDATE task_requirement_versions SET delivered_at = now() "
                "WHERE task_id = $1 AND version <= $2 AND delivered_at IS NULL", task_id, changes.requirement.version)


async def requirement_versions(task_id: str, *, pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """Every version of the task's requirement, oldest first; none for a task never edited."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT version, text, via, created_at, delivered_at FROM task_requirement_versions "
        "WHERE task_id = $1 ORDER BY version", task_id)
    return [dict(row) for row in rows]

