"""Schedules and their runs (``schedules``, ``schedule_profile_overrides``, ``schedule_task_limits``,
``schedule_runs``).

A schedule belongs to a project; its name is unique there ignoring case (a
taken one raises ``asyncpg.UniqueViolationError``). The scheduler
(``looper/agents/scheduler.py``) locks a schedule's row for each firing, so two
servers on one database never fire it twice. A run's final status is written
once; every time comes from the caller, so tests can set the clock.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from functools import lru_cache
from typing import Any

import asyncpg

from ..agents.run_usage import CostStatus
from .connection import get_pool
from .llm_records import TASK_SPEND, _SPEND_ROLE
from . import agent_sessions, subscriptions, tasks

logger = logging.getLogger(__name__)

# The schedule fields a request sets (looper/agents/schedules.py validates them).
FIELDS = ("name", "cron", "timezone", "requirement", "work_dir", "overlap", "max_parallel_runs", "catch_up",
          "run_timeout_mode", "run_timeout_seconds", "run_budget_usd", "gate_command", "gate_timeout_seconds",
          "daily_budget_usd", "daily_budget_equivalent_usd", "notify", "notify_format", "notify_channel", "notify_chat", "user_gates", "template_key", "template_inputs",
          "kind", "command", "env", "env_file", "success_deadline", "alert_failures_after",
          "alert_stale_after_seconds", "alert_overlap_after", "active_hours", "idle_only")

_JSON_FIELDS = ("template_inputs", "env")

QUEUED = "queued"
GATING = "gating"
RUNNING = "running"
OPEN_STATUSES = (QUEUED, GATING, RUNNING)
# Successful task or command runs update last_success_at.
SUCCESS = ("completed", "succeeded")
# The final statuses that count as a failure.
FAILURES = ("failed", "timed_out", "gate_failed", "interrupted")
# A success or a gate that found nothing to do ends a failure streak and updates last_ok_at.
OK = (*SUCCESS, "skipped_gate")
# Runs that ran nothing: they neither carry an unfinished input nor hide one.
NOTHING_RAN = ("skipped_overlap", "skipped_missed", "skipped_budget", "skipped_busy")
# Firings that created no task; one that repeats the schedule's latest run is counted on it (``count_skip``).
SKIPPED = ("skipped_gate", *NOTHING_RAN)
# A run whose input was not done: the next run is given its gate output.
UNFINISHED = ("failed", "timed_out", "gate_failed", "stopped", "cancelled", "interrupted")

_RUN = """
    SELECT r.*, s.manager_id, s.kind, t.status AS task_status, t.title AS task_title FROM schedule_runs r
    JOIN schedules s ON s.id = r.schedule_id LEFT JOIN tasks t ON t.id = r.task_id
"""

Db = asyncpg.Pool | asyncpg.Connection


class ConfigurationChanged(ValueError):
    """The configuration the user confirmed no longer matches the locked schedule."""


def configuration_version(row: Mapping[str, Any], *, project_work_dir: str | None,
                          changes: Mapping[str, Any] | None = None) -> str:
    """Version the settings, including environment values, and, for a command schedule, the directory it runs in:
    its own, or its project's when it sets none, without runtime counters or fire times.
    A directory edit also binds its destination, which may inherit a different project directory."""
    settings = {key: row.get(key) for key in (*FIELDS, "id", "project_id", "manager_id", "enabled",
                                            "profile_overrides", "task_limits")}
    if row.get("subscription"):
        settings["subscription"] = {key: row["subscription"].get(key) for key in subscriptions.FIELDS}
    if row.get("kind") == "command":
        settings["effective_work_dir"] = row.get("work_dir") or project_work_dir or ""
        if changes is not None and "work_dir" in changes:
            settings["updated_effective_work_dir"] = changes["work_dir"] or project_work_dir or ""
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()


async def check_configuration_version(conn: asyncpg.Connection, row: Mapping[str, Any], expected: str | None, *,
                                      changes: Mapping[str, Any] | None = None) -> None:
    """Call under the same row lock as enabling or creating the run."""
    if expected is None:
        return
    project_dir = await conn.fetchval("SELECT work_dir FROM projects WHERE id = $1 FOR SHARE", row["project_id"])
    if configuration_version(row, project_work_dir=project_dir, changes=changes) != expected:
        raise ConfigurationChanged("the schedule configuration changed; run the tool again to ask for confirmation")


def new_run_id() -> str:
    return f"srun-{uuid.uuid4().hex[:12]}"


async def _overrides(db: Db, schedule_ids: list[str]) -> dict[str, dict[str, str]]:
    rows = await db.fetch(
        "SELECT schedule_id, role, profile_id FROM schedule_profile_overrides WHERE schedule_id = ANY($1::text[]) "
        "ORDER BY role", schedule_ids,
    )
    overrides: dict[str, dict[str, str]] = {schedule_id: {} for schedule_id in schedule_ids}
    for row in rows:
        overrides[row["schedule_id"]][row["role"]] = row["profile_id"]
    return overrides


async def _task_limits(db: Db, schedule_ids: list[str]) -> dict[str, dict[str, int]]:
    rows = await db.fetch(
        "SELECT schedule_id, role, max_concurrency FROM schedule_task_limits WHERE schedule_id = ANY($1::text[]) "
        "ORDER BY role", schedule_ids,
    )
    limits: dict[str, dict[str, int]] = {schedule_id: {} for schedule_id in schedule_ids}
    for row in rows:
        limits[row["schedule_id"]][row["role"]] = row["max_concurrency"]
    return limits


async def _with_overrides(db: Db, rows: list[asyncpg.Record]) -> list[dict[str, Any]]:
    ids = [row["id"] for row in rows]
    overrides, limits = await _overrides(db, ids), await _task_limits(db, ids)
    streams = await subscriptions.get_many([row["id"] for row in rows if row["kind"] == "subscription"], db=db)
    views = [{**dict(row), "profile_overrides": overrides[row["id"]], "task_limits": limits[row["id"]],
              **({"subscription": streams.get(row["id"])} if row["kind"] == "subscription" else {})}
             for row in rows]
    for row in views:
        for name in _JSON_FIELDS:
            if isinstance(row.get(name), str):
                row[name] = json.loads(row[name])
        if "planner_session_task_title" in row and row.get("planner_session_task_id"):
            row["planner_session_task_title"] = tasks.task_name(
                title=row["planner_session_task_title"], goal_id=row["planner_session_task_goal_id"],
                requirement=row["planner_session_task_requirement"], task_id=row["planner_session_task_id"])
    return views


# A schedule's row with its project's name.
_WITH_PROJECT = ("SELECT s.*, p.name AS project_name, m.name AS manager_name, mt.name AS template_name, t.title AS planner_session_task_title, "
                 "t.goal_id AS planner_session_task_goal_id, t.requirement AS planner_session_task_requirement "
                 "FROM schedules s JOIN projects p ON p.id = s.project_id "
                 "LEFT JOIN managers m ON m.id = s.manager_id "
                 "LEFT JOIN manager_task_templates mt ON mt.manager_id = s.manager_id AND mt.key = s.template_key "
                 "LEFT JOIN tasks t ON t.id = s.planner_session_task_id")


async def get_schedule(schedule_id: str, *, pool: Db | None = None) -> dict[str, Any] | None:
    """One schedule with its ``project_name``, ``profile_overrides`` (role -> profile id) and ``task_limits`` (role ->
    how many of its tasks' Workers or Reviewers run at once; the roles it sets)."""
    db = pool or get_pool()
    row = await db.fetchrow(f"{_WITH_PROJECT} WHERE s.id = $1", schedule_id)
    return (await _with_overrides(db, [row]))[0] if row else None


async def list_schedules(project_id: str | None = None, *, pool: Db | None = None) -> list[dict[str, Any]]:
    """A project's schedules (every project's without ``project_id``, by project name) by name ignoring case, each
    with its ``project_name``, ``profile_overrides`` and ``task_limits``."""
    db = pool or get_pool()
    rows = await db.fetch(
        f"{_WITH_PROJECT} WHERE $1::text IS NULL OR s.project_id = $1 "
        "ORDER BY lower(p.name), p.id, lower(s.name), s.id",
        project_id,
    )
    return await _with_overrides(db, rows)


async def directory_dependents(project_id: str, *, pool: Db | None = None) -> list[dict[str, Any]]:
    """The project's command schedules that run in its directory (no ``work_dir`` of their own) and will run
    again: enabled, or holding a queued run; by name, each with ``queued``."""
    rows = [row for row in await list_schedules(project_id, pool=pool)
            if row["kind"] == "command" and not row["work_dir"]]
    if not rows:
        return []
    db = pool or get_pool()
    queued = {row["schedule_id"] for row in await db.fetch(
        "SELECT DISTINCT schedule_id FROM schedule_runs WHERE status = $1 AND schedule_id = ANY($2::text[])",
        QUEUED, [row["id"] for row in rows])}
    return [{**row, "queued": row["id"] in queued} for row in rows if row["enabled"] or row["id"] in queued]


async def _set_overrides(conn: asyncpg.Connection, schedule_id: str, profiles: Mapping[str, str]) -> None:
    await conn.execute("DELETE FROM schedule_profile_overrides WHERE schedule_id = $1", schedule_id)
    await conn.executemany(
        "INSERT INTO schedule_profile_overrides (schedule_id, role, profile_id) VALUES ($1, $2, $3)",
        [(schedule_id, role, profile_id) for role, profile_id in profiles.items()],
    )


async def _set_task_limits(conn: asyncpg.Connection, schedule_id: str, limits: Mapping[str, int]) -> None:
    await conn.execute("DELETE FROM schedule_task_limits WHERE schedule_id = $1", schedule_id)
    await conn.executemany(
        "INSERT INTO schedule_task_limits (schedule_id, role, max_concurrency) VALUES ($1, $2, $3)",
        [(schedule_id, role, limit) for role, limit in limits.items()],
    )


async def owner_error(conn: asyncpg.Connection, manager_id: str, *, enabled: bool = True, template_key: str | None = None,
                      creates_tasks: bool = True) -> str | None:
    """Lock the owner after the schedule row, excluding deletion until this write commits.

    Disabled owners may save schedules; free-form schedules always require the owner's task policy to allow them.
    """
    # A firing must also exclude disabling or changing policy until its task is inserted. Creation only needs
    # KEY SHARE to exclude deletion; a disabled owner can still save a schedule.
    lock = "SHARE" if enabled else "KEY SHARE"
    row = await conn.fetchrow(f"SELECT enabled, deleted_at, task_policy FROM managers WHERE id = $1 FOR {lock}",
                              manager_id)
    if row is None or row["deleted_at"] is not None:
        return f"schedule owner {manager_id!r} does not exist or was deleted"
    if enabled and not row["enabled"]:
        return f"schedule owner {manager_id!r} is disabled; enable the Manager first"
    if creates_tasks and row["task_policy"] == "templates_only" and not template_key:
        return f"schedule owner {manager_id!r} requires a template; free-form schedules are not allowed"
    return None


async def create_schedule(conn: asyncpg.Connection, *, project_id: str, fields: Mapping[str, Any],
                          profiles: Mapping[str, str], task_limits: Mapping[str, int] | None = None,
                          created_via: str = "dashboard", manager_id: str = "manager") -> str:
    """A new schedule, disabled; its id."""
    if error := await owner_error(conn, manager_id, enabled=False, template_key=fields.get("template_key"),
                                  creates_tasks=fields.get("kind") != "subscription"):
        raise ValueError(error)
    schedule_id = f"sched-{uuid.uuid4().hex[:12]}"
    columns = [name for name in FIELDS if name in fields]
    values = [json.dumps(fields[name]) if name in _JSON_FIELDS else fields[name] for name in columns]
    placeholders = ", ".join(f"${i}" for i in range(5, len(columns) + 5))
    await conn.execute(
        f"INSERT INTO schedules (id, project_id, created_via, manager_id, {', '.join(columns)}) VALUES ($1, $2, $3, $4, "
        f"{placeholders})",
        schedule_id, project_id, created_via, manager_id, *values,
    )
    await _set_overrides(conn, schedule_id, profiles)
    await _set_task_limits(conn, schedule_id, task_limits or {})
    return schedule_id


async def update_schedule(conn: asyncpg.Connection, schedule_id: str, fields: Mapping[str, Any], *,
                          profiles: Mapping[str, str] | None = None,
                          task_limits: Mapping[str, int] | None = None, snooze_days: int = 30) -> None:
    """Set ``fields`` (any of ``FIELDS``, ``enabled``, ``enabled_at``, ``rule_changed_at`` and ``next_fire_at``),
    and the profile overrides and the task limits when given (each replaces what the schedule had).

    Enabling clears a pause. An unanswered pause also snoozes further questions for ``snooze_days``.
    """
    if "manager_id" in fields:
        raise ValueError("a schedule's owner cannot change")
    if "kind" in fields:
        raise ValueError("a schedule's kind cannot change")
    columns = [name for name in (*FIELDS, "enabled", "enabled_at", "rule_changed_at", "next_fire_at") if name in fields]
    sets = [f"{name} = ${i}" for i, name in enumerate(columns, start=2)]
    values = [json.dumps(fields[name]) if name in _JSON_FIELDS else fields[name] for name in columns]
    if fields.get("enabled") is True:
        sets.append("unanswered_snooze_until = CASE WHEN pause_reason = 'unanswered' "
                    f"THEN now() + make_interval(days => ${len(values) + 2}) ELSE unanswered_snooze_until END")
        sets.append("pause_reason = NULL")
        sets.append("paused_at = NULL")
        values.append(snooze_days)
    await conn.execute(
        f"UPDATE schedules SET {', '.join([*sets, 'updated_at = now()'])} WHERE id = $1",
        schedule_id, *values,
    )
    if profiles is not None:
        await _set_overrides(conn, schedule_id, profiles)
    if task_limits is not None:
        await _set_task_limits(conn, schedule_id, task_limits)


async def add_untrusted_inputs(conn: asyncpg.Connection, schedule_id: str, sources: Sequence[str]) -> None:
    """Note that content from elsewhere (``db.tasks.UntrustedInput``) went into the schedule; never removed."""
    await conn.executemany("INSERT INTO schedule_untrusted_inputs (schedule_id, source) VALUES ($1, $2) "
                           "ON CONFLICT DO NOTHING", [(schedule_id, str(source)) for source in sources])


async def untrusted_inputs(conn: asyncpg.Connection, schedule_id: str) -> tuple[str, ...]:
    """The content from elsewhere that went into the schedule; none for one no model wrote."""
    rows = await conn.fetch("SELECT source FROM schedule_untrusted_inputs WHERE schedule_id = $1 ORDER BY source",
                            schedule_id)
    return tuple(row["source"] for row in rows)


async def delete_schedule(schedule_id: str, *, pool: Db | None = None) -> bool:
    """Delete a schedule and its runs; its tasks stay, without it."""
    db = pool or get_pool()
    return await db.execute("DELETE FROM schedules WHERE id = $1", schedule_id) == "DELETE 1"


async def lock_schedule(conn: asyncpg.Connection, schedule_id: str) -> dict[str, Any] | None:
    """The schedule, its row locked until the transaction ends."""
    row = await conn.fetchrow("SELECT * FROM schedules WHERE id = $1 FOR UPDATE", schedule_id)
    return (await _with_overrides(conn, [row]))[0] if row else None


def planner_storage_label(schedule_id: str) -> str:
    """The session-directory label of a schedule's Planner conversation (``planner-schedule-<id>``)."""
    return f"planner-schedule-{schedule_id}"


async def claim_planner_session(task_id: str) -> dict[str, Any] | None:
    """Claim a new plan's schedule conversation, copying it atomically into the task's session.

    None for an ordinary task or a deleted schedule. A refused claim contains only its reason, never the stored
    conversation; a parallel run cannot read or overwrite it. Reset takes this same schedule row lock.
    """
    async with get_pool().acquire() as conn, conn.transaction():
        schedule_id = await conn.fetchval("SELECT schedule_id FROM tasks WHERE id = $1", task_id)
        if not schedule_id:
            return None
        row = await lock_schedule(conn, schedule_id)
        if row is None:
            return None
        if row["overlap"] == "parallel":
            return {"claimed": False, "reason": "parallel"}
        holder = row["planner_session_task_id"]
        if holder and holder != task_id and await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM tasks WHERE id = $1 AND status = ANY($2::text[]))",
            holder, [*tasks.ACTIVE_STATUSES, tasks.READY],
        ):
            return {"claimed": False, "reason": "another active task holds it"}
        totals = row["planner_session_totals"]
        totals = json.loads(totals) if isinstance(totals, str) else dict(totals or {})
        context = row["planner_session_context_tokens"]
        if context is None and row["planner_session_id"] and holder and holder != task_id:
            # Recover an upgrade's last measurement before moving the holder. Persist it once; a replacement
            # session clears it, and later claims can only consult their immediate predecessor's records.
            context = await conn.fetchval(
                "SELECT context_tokens FROM llm_records WHERE agent_id=$1 AND task_id=$2 ORDER BY id DESC LIMIT 1",
                f"planner-{holder}", holder)
        await agent_sessions.save_session(
            f"planner-{task_id}", row["planner_session_id"], totals,
            runtime_type=row["planner_session_runtime"], provider_id=row["planner_session_provider"],
            profile_id=row["planner_session_profile"], pool=conn,
        )
        await conn.execute("UPDATE schedules SET planner_session_task_id = $2, planner_session_context_tokens = $3 "
                           "WHERE id = $1", schedule_id, task_id, context)
        await conn.execute("UPDATE tasks SET planner_session_label = $2 WHERE id = $1", task_id,
                           planner_storage_label(schedule_id))
        previous = await conn.fetchrow(
            "SELECT status, summary, error FROM schedule_runs WHERE schedule_id = $1 AND finished_at IS NOT NULL "
            "AND task_id IS DISTINCT FROM $2 ORDER BY finished_at DESC, id DESC LIMIT 1", schedule_id, task_id,
        )
        return {"claimed": True, "session_id": row["planner_session_id"], "session_totals": totals,
                "runtime_type": row["planner_session_runtime"], "provider_id": row["planner_session_provider"],
                "profile_id": row["planner_session_profile"], "previous": dict(previous) if previous else None,
                "context_tokens": context,
                "run_cost_usd": row["planner_session_run_cost_usd"]}


async def save_planner_session(task_id: str, session_id: str | None, totals: Mapping[str, Any], *,
                               runtime_type: str | None, provider_id: str | None, profile_id: str | None,
                               context_tokens: int | None = None, run_cost_usd: float | None = None) -> None:
    """Write through only while this task holds the schedule, and never in parallel mode."""
    await get_pool().execute(
        "UPDATE schedules s SET planner_session_id = $1, planner_session_totals = $2::jsonb, "
        "planner_session_runtime = $3, planner_session_provider = $4, planner_session_profile = $5, "
        "planner_session_since = CASE WHEN s.planner_session_id IS DISTINCT FROM $1 THEN now() "
        "ELSE s.planner_session_since END, "
        "planner_session_context_tokens = CASE WHEN s.planner_session_id IS DISTINCT FROM $1 THEN $7 "
        "ELSE COALESCE($7, s.planner_session_context_tokens) END, "
        "planner_session_run_cost_usd = CASE WHEN s.planner_session_id IS DISTINCT FROM $1 THEN $8 "
        "ELSE COALESCE($8, s.planner_session_run_cost_usd) END FROM tasks t "
        "WHERE t.id = $6 AND s.id = t.schedule_id AND s.planner_session_task_id = $6 AND s.overlap <> 'parallel'",
        session_id, json.dumps(dict(totals)), runtime_type, provider_id, profile_id, task_id, context_tokens, run_cost_usd,
    )


async def record_planner_session_run(task_id: str, *, context_tokens: int | None,
                                     planner_cost_usd: float | None) -> None:
    """Keep this run's measured last request and own Planner spend; only its holder publishes to the session."""
    async with get_pool().acquire() as conn, conn.transaction():
        recorded = await conn.fetchrow(
            "SELECT count(*) AS records, CASE WHEN count(*) FILTER (WHERE cost_usd IS NULL) = 0 "
            "THEN sum(cost_usd) END AS cost FROM llm_records WHERE task_id=$1 AND agent_id=$2",
            task_id, f"planner-{task_id}")
        if recorded["records"]:
            planner_cost_usd = recorded["cost"]
        await conn.execute(
            "UPDATE schedules s SET planner_session_context_tokens = COALESCE($2, s.planner_session_context_tokens), "
            "planner_session_run_cost_usd = $3 FROM tasks t WHERE t.id = $1 AND s.id = t.schedule_id "
            "AND s.planner_session_task_id = $1 AND s.overlap <> 'parallel'",
            task_id, context_tokens, planner_cost_usd)
        await conn.execute(
            "UPDATE schedule_runs SET planner_context_tokens = COALESCE($2, planner_context_tokens), "
            "planner_cost_usd = $3, planner_session_after_tokens = CASE WHEN planner_session_action = 'rotated' "
            "THEN COALESCE(planner_session_after_tokens, $2) ELSE planner_session_after_tokens END "
            "WHERE task_id = $1", task_id, context_tokens, planner_cost_usd)


async def record_planner_session_bound(task_id: str, *, action: str, reason: str,
                                       before_tokens: int | None, after_tokens: int | None) -> None:
    """Record the verified compaction or fresh-session fallback on the task's own schedule run."""
    if action not in ("compacted", "rotated") or reason not in ("context", "cost"):
        raise ValueError("invalid planner session bound action or reason")
    await get_pool().execute(
        "UPDATE schedule_runs SET planner_session_action=$2, planner_session_reason=$3, "
        "planner_session_before_tokens=$4, planner_session_after_tokens=$5 WHERE task_id=$1",
        task_id, action, reason, before_tokens, after_tokens)


async def reset_planner_session(schedule_id: str) -> bool | None:
    """Clear stored runtime state under the claim lock; None if absent, otherwise whether an id was cleared."""
    async with get_pool().acquire() as conn, conn.transaction():
        row = await lock_schedule(conn, schedule_id)
        if row is None:
            return None
        await conn.execute(
            "UPDATE schedules SET planner_session_id = NULL, planner_session_totals = '{}'::jsonb, "
            "planner_session_runtime = NULL, planner_session_provider = NULL, planner_session_profile = NULL, "
            "planner_session_task_id = NULL, planner_session_since = NULL, planner_session_context_tokens = NULL, "
            "planner_session_run_cost_usd = NULL WHERE id = $1", schedule_id,
        )
        return row["planner_session_id"] is not None


async def lock_next_due(conn: asyncpg.Connection, now: datetime, *, skip: list[str],
                        kinds: Sequence[str] | None = None) -> dict[str, Any] | None:
    """An enabled schedule due at ``now`` (not one in ``skip``), its row locked; another transaction's locked rows
    are passed over, so a second scheduler never handles the same firing. The lock is the one an update takes
    (``FOR NO KEY UPDATE``): a row held only by a foreign key check, such as a message about its last run being
    recorded, is not passed over."""
    row = await conn.fetchrow(
        """
        SELECT * FROM schedules
        WHERE enabled AND next_fire_at <= $1 AND NOT (id = ANY($2::text[]))
          AND ($3::text[] IS NULL OR kind = ANY($3::text[]))
        ORDER BY next_fire_at, id LIMIT 1 FOR NO KEY UPDATE SKIP LOCKED
        """,
        now, skip, kinds,
    )
    return (await _with_overrides(conn, [row]))[0] if row else None


async def set_fired(conn: asyncpg.Connection, schedule_id: str, *, last_fired_at: datetime,
                    next_fire_at: datetime | None) -> None:
    await conn.execute(
        "UPDATE schedules SET last_fired_at = $2, next_fire_at = $3, updated_at = now() WHERE id = $1",
        schedule_id, last_fired_at, next_fire_at,
    )


async def open_runs(conn: Db, schedule_id: str) -> list[dict[str, Any]]:
    """The schedule's queued and running runs, oldest first, each with its task's status."""
    rows = await conn.fetch(
        f"{_RUN} WHERE r.schedule_id = $1 AND r.status = ANY($2::text[]) ORDER BY r.created_at, r.id",
        schedule_id, list(OPEN_STATUSES),
    )
    return [dict(row) for row in rows]


async def insert_run(conn: Db, *, schedule_id: str, scheduled_for: datetime, trigger: str, status: str,
                     missed: int = 0, fired_at: datetime | None = None, task_id: str | None = None,
                     error: str | None = None, finished_at: datetime | None = None,
                     created_at: datetime | None = None, carried_from: str | None = None,
                     run_timeout_seconds: int | None = None, run_id: str | None = None,
                     started_at: datetime | None = None, log_path: str | None = None,
                     missed_since: datetime | None = None, runner_pid: int | None = None,
                     runner_started: str | None = None) -> str:
    if run_id is None:
        run_id = new_run_id()
    await conn.execute(
        """
        INSERT INTO schedule_runs (id, schedule_id, scheduled_for, fired_at, trigger, missed, status, task_id,
                                   error, finished_at, created_at, carried_from, run_timeout_seconds, started_at, log_path,
                                   missed_since, runner_pid, runner_started)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, COALESCE($11, now()), $12, $13, $14, $15, $16, $17, $18)
        """,
        run_id, schedule_id, scheduled_for, fired_at, trigger, missed, status, task_id, error, finished_at,
        created_at, carried_from, run_timeout_seconds, started_at, log_path, missed_since, runner_pid,
        runner_started,
    )
    return run_id


_RUN_COLUMNS = ("status", "fired_at", "task_id", "summary", "cost_usd", "error", "finished_at", "gate_output",
                "carried_from", "run_timeout_seconds", "execution_snapshot", "started_at", "exit_code", "exit_signal",
                "log_path", "log_bytes", "log_truncated", "log_tail", "runner_pid", "runner_started",
                "planner_context_tokens", "planner_cost_usd", "planner_session_action", "planner_session_reason",
                "planner_session_before_tokens", "planner_session_after_tokens", "failure_kind")


def _run_row(row: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(row)
    if isinstance(result.get("execution_snapshot"), str):
        result["execution_snapshot"] = json.loads(result["execution_snapshot"])
    return result


async def count_skip(conn: Db, schedule_id: str, *, status: str, at: datetime, since: datetime,
                     besides: str | None = None) -> str | None:
    """Count a skipped firing on the schedule's latest run (other than ``besides``, the run being decided) when
    that run is a skip for the same reason recorded since ``since`` (the day's start): its id, its ``firings`` one
    more and its ``finished_at`` ``at``. None when it is not: the firing is then recorded as a run of its own."""
    if status not in SKIPPED:
        raise ValueError(f"not a skip: {status}")
    return await conn.fetchval(
        """
        UPDATE schedule_runs SET firings = firings + 1, finished_at = $3
        WHERE id = (SELECT id FROM schedule_runs WHERE schedule_id = $1 AND id IS DISTINCT FROM $5
                    ORDER BY created_at DESC, id DESC LIMIT 1)
          AND status = $2 AND created_at >= $4
        RETURNING id
        """,
        schedule_id, status, at, since, besides,
    )


async def delete_run(conn: Db, run_id: str) -> None:
    await conn.execute("DELETE FROM schedule_runs WHERE id = $1", run_id)


async def update_run(conn: Db, run_id: str, **fields: Any) -> None:
    """Set a run's ``fields`` (any of ``_RUN_COLUMNS``)."""
    unknown = sorted(set(fields) - set(_RUN_COLUMNS))
    if unknown:
        raise ValueError(f"not a run column: {unknown[0]}")
    sets = [f"{name} = ${i}" for i, name in enumerate(fields, start=2)]
    values = [json.dumps(value) if name == "execution_snapshot" and value is not None else value
              for name, value in fields.items()]
    await conn.execute(f"UPDATE schedule_runs SET {', '.join(sets)} WHERE id = $1", run_id, *values)


async def get_run(run_id: str, *, pool: Db | None = None) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow(f"{_RUN} WHERE r.id = $1", run_id)
    return _run_row(row) if row else None


async def list_runs(schedule_id: str, *, limit: int, before: str | None = None, without: Sequence[str] = (),
                    only: str | None = None, pool: Db | None = None) -> list[dict[str, Any]]:
    """The schedule's runs, newest first, each with its task's status and title: those older than the run
    ``before`` when given, none whose status is in ``without``, and only ``only`` when given."""
    db = pool or get_pool()
    rows = await db.fetch(
        f"""
        {_RUN}
        WHERE r.schedule_id = $1 AND NOT (r.status = ANY($3::text[]))
          AND ($5::text IS NULL OR r.status = $5)
          AND ($4::text IS NULL OR (r.created_at, r.id) < (SELECT b.created_at, b.id FROM schedule_runs b
                                                          WHERE b.id = $4 AND b.schedule_id = $1))
        ORDER BY r.created_at DESC, r.id DESC LIMIT $2
        """,
        schedule_id, limit, list(without), before, only,
    )
    return [_run_row(row) for row in rows]


async def run_stats(schedule_id: str, now: datetime, *, pool: Db | None = None) -> dict[str, dict[str, Any]]:
    """Execution outcomes and durations finished in the last day and week, independent of list filters."""
    db = pool or get_pool()
    row = await db.fetchrow(
        """
        WITH executions AS (
            SELECT r.status, r.finished_at,
                   EXTRACT(EPOCH FROM r.finished_at - CASE WHEN s.kind = 'command' THEN r.started_at
                       ELSE COALESCE(r.started_at, r.fired_at) END) AS seconds
            FROM schedule_runs r JOIN schedules s ON s.id = r.schedule_id
            WHERE r.schedule_id = $1 AND r.status = ANY($3::text[])
              AND finished_at > $2::timestamptz - interval '7 days' AND finished_at <= $2
        )
        SELECT count(*) FILTER (WHERE finished_at > $2 - interval '1 day') AS day_runs,
               count(*) FILTER (WHERE finished_at > $2 - interval '1 day' AND status = ANY($4::text[])) AS day_succeeded,
               count(*) FILTER (WHERE finished_at > $2 - interval '1 day' AND status = ANY($5::text[])) AS day_failed,
               avg(seconds) FILTER (WHERE finished_at > $2 - interval '1 day') AS day_avg_seconds,
               max(seconds) FILTER (WHERE finished_at > $2 - interval '1 day') AS day_max_seconds,
               count(*) AS week_runs,
               count(*) FILTER (WHERE status = ANY($4::text[])) AS week_succeeded,
               count(*) FILTER (WHERE status = ANY($5::text[])) AS week_failed,
               avg(seconds) AS week_avg_seconds, max(seconds) AS week_max_seconds
        FROM executions
        """,
        schedule_id, now, [*SUCCESS, *FAILURES, "stopped", "cancelled"], list(SUCCESS), list(FAILURES),
    )
    stats = {}
    for window in ("day", "week"):
        runs, succeeded = row[f"{window}_runs"], row[f"{window}_succeeded"]
        stats[window] = {
            "runs": runs, "succeeded": succeeded, "failed": row[f"{window}_failed"],
            "success_rate": succeeded / runs if runs else None,
            **{metric: float(row[f"{window}_{metric}"]) if row[f"{window}_{metric}"] is not None else None
               for metric in ("avg_seconds", "max_seconds")},
        }
    return stats


async def run_counts(schedule_id: str, statuses: Sequence[str], *, pool: Db | None = None) -> dict[str, int]:
    """How many of the schedule's firings ended with each of ``statuses`` (0 for none): a run that counts repeated
    skips counts each of its ``firings``."""
    db = pool or get_pool()
    rows = await db.fetch(
        "SELECT status, sum(firings) AS n FROM schedule_runs WHERE schedule_id = $1 AND status = ANY($2::text[]) "
        "GROUP BY status",
        schedule_id, list(statuses),
    )
    counts = {row["status"]: int(row["n"]) for row in rows}
    return {status: counts.get(status, 0) for status in statuses}


async def latest_runs(schedule_ids: list[str], *, pool: Db | None = None) -> dict[str, dict[str, Any]]:
    """Each schedule's newest run, by schedule id (a schedule without runs is left out)."""
    db = pool or get_pool()
    rows = await db.fetch(
        """
        SELECT DISTINCT ON (r.schedule_id) r.*, s.manager_id, s.kind, t.status AS task_status
        FROM schedule_runs r JOIN schedules s ON s.id = r.schedule_id LEFT JOIN tasks t ON t.id = r.task_id
        WHERE r.schedule_id = ANY($1::text[]) ORDER BY r.schedule_id, r.created_at DESC, r.id DESC
        """,
        schedule_ids,
    )
    return {row["schedule_id"]: _run_row(row) for row in rows}


async def finish_run(conn: Db, run_id: str, *, status: str, at: datetime, summary: str | None = None,
                     cost_usd: float | None = None, error: str | None = None, failure_kind: str | None = None) -> bool:
    """Write a running run's final status, once, and the schedule's counters with it (``count_outcome``). False
    when the run is not running (it was finished already), or its schedule was deleted. The schedule's row is
    locked first, as every other writer of a schedule and its runs locks them: a delete, which locks the schedule
    and then its runs, waits for this instead of deadlocking with it."""
    if await conn.fetchval("SELECT s.id FROM schedules s JOIN schedule_runs r ON r.schedule_id = s.id WHERE r.id = $1 "
                           "FOR NO KEY UPDATE OF s", run_id) is None:
        return False
    schedule_id = await conn.fetchval(
        """
        UPDATE schedule_runs SET status = $2, summary = $3, cost_usd = $4, error = $5, finished_at = $6, failure_kind = $7
        WHERE id = $1 AND status = 'running' RETURNING schedule_id
        """,
        run_id, status, summary, cost_usd, error, at, failure_kind,
    )
    if schedule_id is None:
        return False
    await count_outcome(conn, schedule_id, status, at)
    return True


async def count_outcome(conn: Db, schedule_id: str, status: str, at: datetime) -> None:
    """A run's final ``status`` on the schedule's counters: an ok run (``OK``) clears ``consecutive_failures`` and
    sets ``last_ok_at``, and a successful one ``last_success_at`` too; a failure adds one; anything else (a stopped
    or cancelled run, a skip that ran nothing) changes neither."""
    if status in OK:
        await conn.execute(
            "UPDATE schedules SET consecutive_failures = 0, last_ok_at = $2, "
            "last_success_at = CASE WHEN $3 THEN $2 ELSE last_success_at END WHERE id = $1",
            schedule_id, at, status in SUCCESS,
        )
    elif status in FAILURES:
        await conn.execute("UPDATE schedules SET consecutive_failures = consecutive_failures + 1 WHERE id = $1",
                           schedule_id)


async def finish_command_run(conn: Db, run_id: str, *, status: str, at: datetime,
                             error: str | None, **fields: Any) -> bool:
    """Finish a command once, locking its schedule before its run as other writers do."""
    allowed = {"started_at", "exit_code", "exit_signal", "log_bytes", "log_truncated", "log_tail"}
    if unknown := sorted(set(fields) - allowed):
        raise ValueError(f"not a command result column: {unknown[0]}")
    if await conn.fetchval("SELECT s.id FROM schedules s JOIN schedule_runs r ON r.schedule_id = s.id WHERE r.id = $1 "
                           "FOR NO KEY UPDATE OF s", run_id) is None:
        return False
    sets = ["status = $2", "error = $3", "finished_at = $4"]
    sets.extend(f"{name} = ${i}" for i, name in enumerate(fields, start=5))
    schedule_id = await conn.fetchval(
        f"UPDATE schedule_runs SET {', '.join(sets)} WHERE id = $1 AND status = 'running' RETURNING schedule_id",
        run_id, status, error, at, *fields.values(),
    )
    if schedule_id is None:
        return False
    await count_outcome(conn, schedule_id, status, at)
    return True


async def running_run_of_task(task_id: str, *, pool: Db | None = None) -> dict[str, Any] | None:
    """The running run whose task is ``task_id``."""
    db = pool or get_pool()
    row = await db.fetchrow(f"{_RUN} WHERE r.task_id = $1 AND r.status = 'running'", task_id)
    return dict(row) if row else None


async def running_runs(*, pool: Db | None = None) -> list[dict[str, Any]]:
    """Every running run with its task's status (NULL when the task was deleted) and ``project_id``; its own
    ``run_timeout_seconds`` is the timeout it started with."""
    db = pool or get_pool()
    rows = await db.fetch(
        """
        SELECT r.*, t.status AS task_status, t.result_summary, t.error AS task_error, s.project_id, s.kind, s.timezone
        FROM schedule_runs r JOIN schedules s ON s.id = r.schedule_id LEFT JOIN tasks t ON t.id = r.task_id
        WHERE r.status = 'running'
        """,
    )
    return [dict(row) for row in rows]


async def named_running(*, pool: Db | None = None) -> list[dict[str, Any]]:
    """Running schedule runs with the schedule's name, its timezone and its project's name."""
    db = pool or get_pool()
    rows = await db.fetch(
        """
        SELECT r.id, r.schedule_id, r.fired_at, s.name, s.timezone, p.name AS project_name
        FROM schedule_runs r
        JOIN schedules s ON s.id = r.schedule_id
        JOIN projects p ON p.id = s.project_id
        WHERE r.status = 'running'
        ORDER BY r.fired_at, r.id
        """,
    )
    return [dict(row) for row in rows]


async def schedules_with_queued_runs(*, kinds: Sequence[str] | None = None, pool: Db | None = None) -> list[str]:
    db = pool or get_pool()
    rows = await db.fetch(
        "SELECT DISTINCT r.schedule_id FROM schedule_runs r JOIN schedules s ON s.id = r.schedule_id "
        "WHERE r.status = 'queued' AND ($1::text[] IS NULL OR s.kind = ANY($1::text[]))", kinds,
    )
    return [row["schedule_id"] for row in rows]


async def recent_runs(conn: Db, schedule_id: str, *, limit: int) -> list[dict[str, Any]]:
    """The schedule's newest runs that have ended or were skipped, newest first, for the next run's context."""
    rows = await conn.fetch(
        f"{_RUN} WHERE r.schedule_id = $1 AND NOT (r.status = ANY($2::text[])) "
        "ORDER BY r.created_at DESC, r.id DESC LIMIT $3",
        schedule_id, list(OPEN_STATUSES), limit,
    )
    return [dict(row) for row in rows]


async def unhanded_runs(conn: Db, schedule_id: str, *, besides: str | None = None) -> list[dict[str, Any]]:
    """The schedule's runs that ended without finishing their input (``UNFINISHED``, with a gate output) and have not
    handed it on to a later run yet (``carried_on``), oldest to end first; not ``besides``, the run being started.
    A ``parallel`` schedule's runs end in any order, and several may fail before the next one starts."""
    rows = await conn.fetch(
        """
        SELECT * FROM schedule_runs
        WHERE schedule_id = $1 AND status = ANY($2::text[]) AND NOT carried_on AND finished_at IS NOT NULL
          AND btrim(COALESCE(gate_output, '')) <> '' AND id IS DISTINCT FROM $3
        ORDER BY finished_at, id
        """,
        schedule_id, list(UNFINISHED), besides,
    )
    return [_run_row(row) for row in rows]


async def hand_on(conn: Db, run_ids: Sequence[str]) -> None:
    """Mark these runs' unfinished input as handed on: no later run is given it again."""
    if run_ids:
        await conn.execute("UPDATE schedule_runs SET carried_on = true WHERE id = ANY($1::text[])", list(run_ids))


async def spent_since(conn: Db, schedule_id: str, since: datetime) -> float:
    """What the schedule's runs fired since ``since`` cost.

    A running run counts its task so far, as ``task_costs`` does, and a room consult is part of that cost. A
    finished run counts its recorded cost. When that record is an older settlement and leaves a room consult out,
    the live task cost is used instead, and it is not added twice when the settlement already includes the consult.
    A run with no consult keeps its recorded cost.
    """
    return (await spent_since_each(conn, [schedule_id], since))[schedule_id]


@lru_cache(maxsize=256)
def _warn_unknown_spend(schedule_id: str, since: datetime, models: str) -> None:
    logger.warning("Schedule %s daily spend cap cannot be verified: cost_status=%s for models %s; "
                   "spend is only the known subtotal", schedule_id, CostStatus.UNKNOWN.value, models)


async def spent_since_each(conn: Db, schedule_ids: list[str], since: datetime, *,
                           statuses: dict[str, str] | None = None) -> dict[str, float]:
    """``spent_since`` for each of ``schedule_ids``, in one query."""
    # Consults and subscription checks can postdate a run's settlement. Include their live subtotal once;
    # other task runs keep their settled cost rather than letting later unrelated records move it.
    role = _SPEND_ROLE.replace("agent_id", "l.agent_id")
    linked = "l.id = ANY(ARRAY[sr.record_id, sr.retry_record_id, sr.check_record_id])"
    rows = await conn.fetch(
        f"""
        SELECT r.schedule_id, sum(
                   CASE WHEN consult.spent > 0 OR subscription.spent IS NOT NULL
                        THEN GREATEST(COALESCE(r.cost_usd::numeric, 0),
                                      COALESCE(live.spent, 0) + COALESCE(subscription.spent, 0))
                        ELSE COALESCE(r.cost_usd::numeric, live.spent) END) AS spent,
               string_agg(DISTINCT unknown.models, ', ') AS unknown_models,
               bool_or(s.daily_budget_usd IS NOT NULL) AS has_cap
        FROM schedule_runs r JOIN schedules s ON s.id = r.schedule_id
        LEFT JOIN subscription_runs sr ON sr.run_id = r.id
        LEFT JOIN LATERAL (
            SELECT sum(g.cost_usd) AS spent FROM (
                SELECT round(sum(l.cost_usd::numeric), 6) AS cost_usd
                FROM llm_records l WHERE l.task_id = r.task_id
                AND {TASK_SPEND.replace("agent_id", "l.agent_id")}
                GROUP BY {role}, l.model
            ) g
        ) live ON true
        LEFT JOIN LATERAL (
            SELECT COALESCE(sum(l.cost_usd::numeric), 0) AS spent
            FROM llm_records l WHERE l.task_id = r.task_id AND ({role}) = 'consult'
        ) consult ON true
        LEFT JOIN LATERAL (
            SELECT sum(l.cost_usd::numeric) AS spent FROM llm_records l
            WHERE {linked} AND NOT COALESCE(l.task_id = r.task_id
                AND {TASK_SPEND.replace("agent_id", "l.agent_id")}, false)
        ) subscription ON true
        LEFT JOIN LATERAL (
            SELECT string_agg(DISTINCT COALESCE(
                       CASE WHEN jsonb_typeof(l.metadata->'unknown_price_models') = 'array'
                            THEN NULLIF(l.metadata->>'unknown_price_models', '[]') END,
                       l.metadata->>'model_reported', l.model, 'unknown model'), ', ') AS models
            FROM llm_records l
            WHERE ((l.task_id = r.task_id AND {TASK_SPEND.replace("agent_id", "l.agent_id")})
                   OR {linked})
                AND l.status <> 'running' AND l.cost_usd IS NULL
                AND (COALESCE(l.input_tokens, 0) + COALESCE(l.output_tokens, 0)
                     + COALESCE(l.cache_read_tokens, 0) + COALESCE(l.cache_creation_tokens, 0) > 0
                     OR l.metadata->>'cost_status' = 'unknown'
                     OR (jsonb_typeof(l.metadata->'unknown_price_models') = 'array'
                         AND l.metadata->'unknown_price_models' <> '[]'::jsonb))
        ) unknown ON true
        WHERE r.schedule_id = ANY($1::text[]) AND r.fired_at >= $2 GROUP BY r.schedule_id
        """,
        schedule_ids, since,
    )
    for row in rows:
        if row["unknown_models"] and row["has_cap"]:
            _warn_unknown_spend(row["schedule_id"], since, row["unknown_models"])
    if statuses is not None:
        unknown = {row["schedule_id"] for row in rows if row["unknown_models"]}
        statuses.update({sid: (CostStatus.UNKNOWN if sid in unknown else CostStatus.KNOWN).value
                         for sid in schedule_ids})
    spent = {row["schedule_id"]: float(row["spent"] or 0) for row in rows}
    return {schedule_id: spent.get(schedule_id, 0.0) for schedule_id in schedule_ids}


async def fail_gating_runs(conn: Db, at: datetime) -> int:
    """Runs left checking their gate by a server that stopped: gate_failed (a failure each)."""
    rows = await conn.fetch(
        "UPDATE schedule_runs SET status = 'gate_failed', finished_at = $1, "
        "error = 'the server stopped while the gate ran' WHERE status = 'gating' RETURNING schedule_id", at,
    )
    for row in rows:
        await count_outcome(conn, row["schedule_id"], "gate_failed", at)
    return len(rows)


async def set_alert(conn: Db, schedule_id: str, column: str, at: datetime | None) -> int:
    """Start (``at``) or end (None) an alert, once. Answers the notice episode the switch opened or closed
    (``schedule_notice_retries.flip``), or 0 when the alert already was in that state."""
    if column not in ("failures_alert_at", "stale_alert_at", "deadline_alert_at", "overlap_alert_at"):
        raise ValueError(f"not an alert column: {column}")
    condition = f"{column} IS NULL" if at is not None else f"{column} IS NOT NULL"
    return await _flip_alert(conn, schedule_id, column, at,
                             f"UPDATE schedules SET {column} = $2 WHERE id = $1 AND {condition}", schedule_id, at)


async def _flip_alert(conn: Db, schedule_id: str, column: str, at: datetime | None, update: str, *args: Any) -> int:
    """Run the switch's ``update`` and, when it changed the schedule, record the notice episode with it."""
    from .schedule_notice_retries import _transaction, flip

    async with _transaction(conn) as tx:
        row = await tx.fetchrow(f"{update} RETURNING consecutive_failures", *args)
        if row is None:
            return 0
        kind = column.removesuffix("_alert_at")
        return await flip(tx, schedule_id, kind, opened=at is not None, now=at,
                          failures=row["consecutive_failures"] if kind == "failures" and at is not None else None)


async def start_stale_alert(conn: Db, schedule_id: str, at: datetime, *, last_ok_at: datetime | None) -> int:
    """Start the stale alert, once, while the schedule's latest ok run is still ``last_ok_at``, the one its deadline
    was found from: 0 when it already started, or when a run went well since (a long run that succeeded after
    the pass read the schedule), which leaves it not stale. Otherwise the notice episode it opened."""
    return await _flip_alert(
        conn, schedule_id, "stale_alert_at", at,
        "UPDATE schedules SET stale_alert_at = $2 WHERE id = $1 AND stale_alert_at IS NULL "
        "AND last_ok_at IS NOT DISTINCT FROM $3", schedule_id, at, last_ok_at)


async def start_deadline_alert(conn: Db, schedule_id: str, at: datetime, *, last_ok_at: datetime | None) -> int:
    """Start the deadline alert once, unless a successful run has finished since the candidate was read. Answers the
    notice episode it opened, or 0."""
    return await _flip_alert(
        conn, schedule_id, "deadline_alert_at", at,
        "UPDATE schedules SET deadline_alert_at = $2 WHERE id = $1 AND deadline_alert_at IS NULL "
        "AND last_ok_at IS NOT DISTINCT FROM $3", schedule_id, at, last_ok_at)


async def add_overlap(conn: Db, schedule_id: str) -> int:
    """Count a skipped firing in the same transaction that records it."""
    return await conn.fetchval(
        "UPDATE schedules SET consecutive_overlaps = consecutive_overlaps + 1 WHERE id = $1 "
        "RETURNING consecutive_overlaps", schedule_id)


async def reset_overlaps(conn: Db, schedule_id: str) -> int:
    """Reset the streak for a started run. Answers the notice episode this closed when the overlap alert needs its
    recovery, otherwise 0."""
    from .schedule_notice_retries import _transaction, flip

    async with _transaction(conn) as tx:
        # A notification's foreign key holds KEY SHARE; resetting non-key columns must not wait on it.
        was = await tx.fetchval(
            "UPDATE schedules s SET consecutive_overlaps = 0, overlap_alert_at = NULL "
            "FROM (SELECT overlap_alert_at AS was FROM schedules WHERE id = $1 FOR NO KEY UPDATE) old "
            "WHERE s.id = $1 RETURNING old.was IS NOT NULL", schedule_id)
        return await flip(tx, schedule_id, "overlap", opened=False, now=None) if was else 0


async def insert_notification(conn: Db, *, schedule_id: str, run_id: str | None, kind: str, channel: str | None,
                              chat: str | None, text: str, status: str, error: str | None,
                              manager_event_id: int | None = None, once: bool = False) -> str:
    """Record a message; ``created_at`` is the database's clock, so the outbox keeps the order they were sent in.
    ``manager_event_id``: the completion event that told the run (the Manager's reply, or its fallback); ``once``:
    not when the event already has a row of this kind and status (an outbox repaired after a write that failed)."""
    notification_id = f"note-{uuid.uuid4().hex[:12]}"
    await conn.execute(
        "INSERT INTO schedule_notifications (id, schedule_id, run_id, kind, channel, chat, text, status, error, "
        "manager_event_id, created_at) SELECT $1, $2, $3, $4, $5, $6, $7, $8, $9, $10::bigint, clock_timestamp() "
        "WHERE NOT $11 OR NOT EXISTS (SELECT 1 FROM schedule_notifications WHERE manager_event_id = $10::bigint "
        "AND kind = $4 AND status = $8)",
        notification_id, schedule_id, run_id, kind, channel, chat, text, status, error, manager_event_id, once,
    )
    return notification_id


async def list_notifications(schedule_id: str, *, limit: int, pool: Db | None = None) -> list[dict[str, Any]]:
    db = pool or get_pool()
    rows = await db.fetch("SELECT * FROM schedule_notifications WHERE schedule_id = $1 "
                          "ORDER BY created_at DESC, id DESC LIMIT $2", schedule_id, limit)
    return [dict(row) for row in rows]


async def channel_delivery_streak(channel_id: str, *, success_after: datetime | None = None,
                                  outcomes: Sequence[tuple[datetime, bool]] = ()) -> dict[str, Any]:
    """The latest success and first failure after it, across schedules (dashboard-only rows are not sends)."""
    from ..agents.message import builtin_channel_id

    # Older schedules store a built-in's type; numbered bots already use their channel id.
    aliases = [channel_id, *(kind for kind in ('telegram', 'lark', 'lark_bot') if builtin_channel_id(kind) == channel_id)]
    row = await get_pool().fetchrow(
        "WITH outcomes AS (SELECT status, created_at FROM schedule_notifications WHERE channel = ANY($1::text[]) "
        "AND status IN ('sent', 'failed') UNION ALL SELECT status, created_at "
        "FROM unnest($3::timestamptz[], $4::text[]) AS receipts(created_at, status)), "
        "latest AS (SELECT greatest(max(created_at) FILTER (WHERE status = 'sent'), "
        "$2::timestamptz) AS success_at FROM outcomes) SELECT success_at, "
        "(SELECT max(created_at) FROM outcomes WHERE status = 'failed') AS last_failed_at, "
        "(SELECT min(created_at) FROM outcomes WHERE status = 'failed' "
        "AND (success_at IS NULL OR created_at > success_at)) AS failed_since FROM latest", aliases, success_after,
        [at for at, _ in outcomes], ['sent' if success else 'failed' for _, success in outcomes])
    return dict(row)


async def prune_runs(conn: Db, before: datetime) -> int:
    """Delete one batch of expired terminal runs, keeping each schedule's newest runs."""
    from ..agents.housekeeping import KEEP_LATEST_RUNS, PRUNE_BATCH

    # Unfinished inputs are kept until handed on; deleting the schedule removes them.
    result = await conn.execute(
        "DELETE FROM schedule_runs WHERE id IN (SELECT id FROM ("
        "SELECT id, finished_at, status, carried_on, gate_output, row_number() OVER ("
        "PARTITION BY schedule_id ORDER BY created_at DESC, id DESC) AS rn FROM schedule_runs) r "
        "WHERE rn > $2 AND finished_at < $1 AND NOT (status = ANY($3::text[])) "
        "AND NOT (NOT carried_on AND status = ANY($5::text[]) AND btrim(COALESCE(gate_output, '')) <> '') LIMIT $4)",
        before, KEEP_LATEST_RUNS, list(OPEN_STATUSES), PRUNE_BATCH, list(UNFINISHED))
    return int(result.split()[-1])


async def prune_notifications(conn: Db, before: datetime) -> int:
    """Delete one batch of notifications older than the retention cutoff, and the same batch of settled notice
    retries (a pending or in-flight retry stays). The count is the notifications removed."""
    from ..agents.housekeeping import PRUNE_BATCH
    from .schedule_notice_retries import prune_settled

    result = await conn.execute(
        "DELETE FROM schedule_notifications WHERE id IN ("
        "SELECT id FROM schedule_notifications WHERE created_at < $1 LIMIT $2)", before, PRUNE_BATCH)
    await prune_settled(conn, before, PRUNE_BATCH)
    return int(result.split()[-1])


async def run_states(conn: Db, run_ids: Sequence[str]) -> dict[str, str]:
    rows = await conn.fetch("SELECT id, status FROM schedule_runs WHERE id = ANY($1::text[])", list(run_ids))
    return {row["id"]: row["status"] for row in rows}


async def open_log_paths(conn: Db) -> set[str]:
    rows = await conn.fetch("SELECT log_path FROM schedule_runs WHERE status = ANY($1::text[]) "
                            "AND log_path IS NOT NULL", list(OPEN_STATUSES))
    return {row["log_path"] for row in rows}


async def enabled_schedules(*, pool: Db | None = None) -> list[dict[str, Any]]:
    db = pool or get_pool()
    return await _with_overrides(db, await db.fetch("SELECT * FROM schedules WHERE enabled"))


async def deadline_candidates(*, pool: Db | None = None) -> list[dict[str, Any]]:
    """Enabled schedules with a deadline whose alert has not started."""
    db = pool or get_pool()
    return await _with_overrides(db, await db.fetch(
        f"{_WITH_PROJECT} WHERE s.enabled AND s.success_deadline IS NOT NULL AND s.deadline_alert_at IS NULL"))


async def first_run_at(conn: Db, schedule_id: str) -> datetime | None:
    return await conn.fetchval("SELECT min(scheduled_for) FROM schedule_runs WHERE schedule_id = $1", schedule_id)


# The one definition of a failing schedule, used by the Schedules page and by the work list's total.
# A schedule the operator turned off is not failing, even with counters or alerts still set: enabled is
# false and pause_reason is empty (the dashboard writes no reason) or 'operator' (PauseReason.OPERATOR).
# The pause Looper writes itself stays failing: 'unanswered' (PauseReason.UNANSWERED, written by
# unanswered_pushes.claim_pause). 'budget' and 'quota' are not an operator turn-off, so a counter on them
# still counts; no writer sets those two reasons on a schedule.
_NOT_OPERATOR_OFF = "(s.enabled OR (s.pause_reason IS NOT NULL AND s.pause_reason <> 'operator'))"
FAILING_PREDICATE = (
    f"({_NOT_OPERATOR_OFF} AND ("
    "s.consecutive_failures > 0 OR s.failures_alert_at IS NOT NULL OR s.stale_alert_at IS NOT NULL "
    "OR s.deadline_alert_at IS NOT NULL OR s.overlap_alert_at IS NOT NULL "
    "OR (NOT s.enabled AND s.pause_reason = 'unanswered')))")


async def failing_count(*, project_id: str | None = None, db: Db | None = None) -> int:
    """How many schedules ``failing`` lists, optionally of one project."""
    db = db or get_pool()
    return await db.fetchval(
        f"SELECT count(*) FROM schedules s WHERE {FAILING_PREDICATE} AND ($1::text IS NULL OR s.project_id = $1)",
        project_id)


async def failing(*, db: Db | None = None) -> list[dict[str, Any]]:
    """The failing schedules (failures in a row, an alert active, or paused as unanswered), those with an alert
    first, each with its project and the status of its last finished run. A schedule the operator turned off is
    not included."""
    db = db or get_pool()
    rows = await db.fetch(
        f"""
        SELECT s.id, s.name, s.project_id, p.name AS project_name, s.timezone, s.consecutive_failures,
               s.failures_alert_at, s.stale_alert_at, s.deadline_alert_at, s.overlap_alert_at, s.last_success_at, s.last_ok_at,
               s.pause_reason, s.paused_at,
               (SELECT r.status FROM schedule_runs r WHERE r.schedule_id = s.id AND NOT (r.status = ANY($1::text[]))
                ORDER BY r.created_at DESC, r.id DESC LIMIT 1) AS last_status
        FROM schedules s JOIN projects p ON p.id = s.project_id
        WHERE {FAILING_PREDICATE}
        ORDER BY (s.failures_alert_at IS NULL AND s.stale_alert_at IS NULL
                  AND s.deadline_alert_at IS NULL AND s.overlap_alert_at IS NULL),
                 s.consecutive_failures DESC, lower(s.name)
        """,
        list(OPEN_STATUSES),
    )
    return [dict(row) for row in rows]


async def overview(since: datetime, *, pool: Db | None = None) -> dict[str, Any]:
    """Every project's schedules at a glance: the counts, the next fires, the failing ones and the runs skipped
    since ``since``, by reason."""
    db = pool or get_pool()
    counts = await db.fetchrow("SELECT count(*) AS total, count(*) FILTER (WHERE enabled) AS enabled FROM schedules")
    upcoming = await db.fetch(
        "SELECT s.id, s.name, s.project_id, p.name AS project_name, s.next_fire_at, s.timezone "
        "FROM schedules s JOIN projects p ON p.id = s.project_id WHERE s.enabled AND s.next_fire_at IS NOT NULL "
        "ORDER BY s.next_fire_at, s.id LIMIT 5",
    )
    failing_rows = await failing(db=db)
    skipped = await db.fetch(
        "SELECT status, sum(firings) AS n FROM schedule_runs WHERE created_at >= $1 AND status = ANY($2::text[]) "
        "GROUP BY status", since, list(SKIPPED),
    )
    return {"total": counts["total"], "enabled": counts["enabled"],
            "upcoming": [dict(row) for row in upcoming], "failing": failing_rows,
            "skipped": {row["status"]: row["n"] for row in skipped}}
