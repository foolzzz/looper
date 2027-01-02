"""Bound schedule history and runtime files without disturbing active command runs."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import errno
import logging
import os
from pathlib import Path
import shutil
from typing import Any

from ..db import (connection as db_connection, decision_snapshots, idle_checks, manager_events, proactive_deliveries,
                  schedules as db_schedules, llm_requests, channel_outbox, provider_admission)
from . import admission, attention_acks, chat_attachments, scheduler_settings, task_containers
from .command_runs import CommandRuns, Finished, Lost, LOGS_DIR, RUNNER_DIR, RUNS_DIR
from .llmrec import ROUTES_DIR, RouteFile
from .llmrec import settings as llmrec_settings

logger = logging.getLogger(__name__)

INTERVAL = timedelta(hours=1)
KEEP_LATEST_RUNS = 100
PRUNE_BATCH = 5000
SCHEDULED_TASKS_PRUNE_BATCH = 500
LLM_RECORD_EVENTS_RETENTION_DAYS = 30
LOG_TOTAL_MAX_BYTES = 2 * 1024**3
ROTATE_AT_BYTES = 20 * 1024**2
ROTATE_KEEP = 5
RUNNER_FILE_MAX_AGE = timedelta(days=31)
ROTATED = ("serve.log", "probe.log")
MIB = 1024**2


@dataclass
class Report:
    runs: int = 0
    notifications: int = 0
    scheduled_tasks: int = 0
    llm_record_events: int = 0
    manager_events: int = 0
    channel_outbox: int = 0
    provider_admission_events: int = 0
    decision_snapshots: int = 0
    proactive_deliveries: int = 0
    proactive_bodies: int = 0
    idle_checks: int = 0
    attention_acks: int = 0
    logs: int = 0
    log_bytes: int = 0
    run_dirs: int = 0
    runner_files: int = 0
    llm_requests: int = 0
    llm_routes: int = 0
    llm_route_files: int = 0
    chat_attachments: int = 0
    skill_tombstones: int = 0
    skill_proposals_expired: int = 0
    lessons_expired: int = 0
    lesson_injections: int = 0
    rotated: list[str] = field(default_factory=list)
    failed_steps: dict[str, str] = field(default_factory=dict)


@contextmanager
def _step(report: Report, name: str) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        cause = f"{type(exc).__name__}: {exc}"
        report.failed_steps[name] = cause
        logger.warning("housekeeping step %s failed: %s", name, cause)


def _log_files(logs_root: Path) -> list[tuple[float, Path, int]]:
    files = []
    for path in logs_root.glob("*/*.log"):
        try:
            stat = path.stat()
            files.append((stat.st_mtime, path, stat.st_size))
        except FileNotFoundError:
            pass
    return files


def prune_logs(logs_root: Path, before: datetime, total_max: int, keep: set[Path]) -> tuple[int, int]:
    """Expire logs, then evict the oldest until under the cap; active logs count but stay."""
    return _prune_logs(logs_root, _log_files(logs_root), before, total_max, keep)


def _prune_logs(logs_root: Path, files: list[tuple[float, Path, int]], before: datetime,
                total_max: int, keep: set[Path]) -> tuple[int, int]:
    keep = {path.resolve() for path in keep}
    remaining = []
    deleted = deleted_bytes = 0
    for mtime, path, size in files:
        try:
            protected = path.resolve() in keep
            if mtime < before.timestamp() and not protected:
                path.unlink()
                deleted += 1
                deleted_bytes += size
            else:
                remaining.append((mtime, path, size, protected))
        except FileNotFoundError:
            continue
    total = sum(size for _, _, size, _ in remaining)
    for _, path, size, protected in sorted(remaining):
        if total <= total_max:
            break
        if protected:
            continue
        try:
            path.unlink()
        except FileNotFoundError:
            total -= size
            continue
        deleted += 1
        deleted_bytes += size
        total -= size
    for directory in logs_root.glob("*"):
        if directory.is_dir():
            try:
                directory.rmdir()
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
    return deleted, deleted_bytes


def prune_runner_files(runner_dir: Path, current: Path | None, now: datetime) -> int:
    current = current.resolve() if current is not None else None
    before = (now - RUNNER_FILE_MAX_AGE).timestamp()
    deleted = 0
    for path in runner_dir.glob("runner-*.py"):
        try:
            if path.resolve() != current and path.stat().st_mtime < before:
                path.unlink()
                deleted += 1
        except FileNotFoundError:
            pass
    return deleted


def rotate(path: Path, *, at_bytes: int, keep: int) -> bool:
    """Copy and truncate: service managers keep appending through the original inode."""
    try:
        if path.stat().st_size < at_bytes:
            return False
        for number in range(keep - 1, 0, -1):
            try:
                os.replace(f"{path}.{number}", f"{path}.{number + 1}")
            except FileNotFoundError:
                pass
        shutil.copyfile(path, f"{path}.1")
        os.truncate(path, 0)
    except FileNotFoundError:
        return False
    return True


def _run_directories(runtime_root: Path, now: datetime) -> list[dict[str, Any]]:
    runs = []
    for path in (runtime_root / RUNS_DIR).glob("*"):
        try:
            if path.is_dir():
                runs.append({"id": path.name, "created_at": datetime.fromtimestamp(path.stat().st_mtime, now.tzinfo)})
        except FileNotFoundError:
            pass
    return runs


def _prune_run_directories(commands: CommandRuns, runs: list[dict[str, Any]], now: datetime) -> int:
    deleted = 0
    for run_id, state in commands.inspect(runs, now, strict=True).items():
        if isinstance(state, (Finished, Lost)):
            try:
                shutil.rmtree(commands.root / RUNS_DIR / run_id)
                deleted += 1
            except FileNotFoundError:
                pass
    return deleted


def prune_route_files(directory: Path, now: datetime) -> int:
    deleted = 0
    unreadable = 0
    active = 0
    for path in directory.glob("*.json"):
        try:
            stat = path.stat()
            try:
                route = RouteFile.read(path, allow_legacy=True)
            except TypeError:
                route = RouteFile.read(path)
            if route is None:
                unreadable += 1
                if stat.st_mtime < (now - timedelta(days=7)).timestamp():
                    logger.warning("housekeeping skipped unreadable llmrec route file %s", path.name)
                continue
            ended = datetime.fromisoformat(route.ended_at) if route.ended_at else None
            if ended is None:
                active += 1
                continue
            if (ended < now - timedelta(days=1)
                    or stat.st_mtime < (now - timedelta(days=7)).timestamp()):
                # RouteFile.write atomically replaces the file. Recheck its identity so a fresh
                # bind/release that happened during the read is kept for the next pass.
                current = path.stat()
                if (stat.st_ino, stat.st_mtime_ns) != (current.st_ino, current.st_mtime_ns):
                    continue
                path.unlink()
                deleted += 1
        except FileNotFoundError:
            pass
    if unreadable or deleted:
        logger.debug(
            "housekeeping llmrec route files deleted=%d active=%d unreadable=%d",
            deleted,
            active,
            unreadable,
        )
    return deleted


async def _prune_llm_record_events(conn: Any, before: datetime, *, batch_size: int = PRUNE_BATCH) -> int:
    """Delete one bounded batch of stream events belonging to finished records older than ``before``."""
    result = await conn.execute(
        "DELETE FROM llm_record_events WHERE (record_id, seq) IN ("
        "SELECT e.record_id, e.seq FROM llm_record_events e "
        "JOIN llm_records r ON r.id = e.record_id "
        "WHERE e.created_at < $1 AND r.status <> 'running' LIMIT $2)",
        before, batch_size,
    )
    return int(result.split()[-1])


async def _prune_expired_scheduled_tasks(conn: Any, before: datetime, *,
                                         batch_size: int = SCHEDULED_TASKS_PRUNE_BATCH) -> int:
    """Delete one bounded batch of expired terminal scheduled tasks no longer referenced by runs, sessions, or
    uncleaned on-disk worktrees."""
    rows = await conn.fetch(
        "SELECT t.id FROM tasks t "
        "WHERE t.schedule_id IS NOT NULL "
        "AND t.status IN ('completed', 'failed', 'cancelled', 'stopped') "
        "AND COALESCE(t.completed_at, t.attempt_ended_at, t.updated_at, t.created_at) < $1 "
        "AND NOT EXISTS (SELECT 1 FROM schedule_runs sr WHERE sr.task_id = t.id) "
        "AND NOT EXISTS (SELECT 1 FROM schedules s WHERE s.planner_session_task_id = t.id) "
        "AND NOT EXISTS (SELECT 1 FROM task_worktrees tw WHERE tw.task_id = t.id AND tw.state = 'active') "
        "AND NOT EXISTS (SELECT 1 FROM step_workspaces sw WHERE sw.task_id = t.id AND sw.removed_at IS NULL) "
        "ORDER BY t.created_at, t.id LIMIT $2 FOR UPDATE SKIP LOCKED",
        before, batch_size,
    )
    task_ids = [row["id"] for row in rows]
    if not task_ids:
        return 0
    await conn.execute("DELETE FROM task_steps WHERE task_id = ANY($1::text[])", task_ids)
    await conn.execute("DELETE FROM activity WHERE task_id = ANY($1::text[])", task_ids)
    await conn.execute("DELETE FROM task_plans WHERE task_id = ANY($1::text[])", task_ids)
    await conn.execute("DELETE FROM agent_sessions WHERE agent_id = ANY($1::text[])",
                       [f"planner-{tid}" for tid in task_ids])
    result = await conn.execute("DELETE FROM tasks WHERE id = ANY($1::text[])", task_ids)
    return int(result.split()[-1])


async def _prune_llm_requests(report: Report, now: datetime) -> None:
    async with db_connection.transaction() as conn:
        retention = await llmrec_settings.settings_view(conn)
    before = now - timedelta(days=retention["retention_days"]["value"])
    cap = int(retention["max_total_mb"]["value"] * MIB)
    while True:
        async with db_connection.transaction() as conn:
            measured = await llm_requests.fill_missing_stored_bytes(conn)
        if measured == 0:
            break
    for _ in range(10):
        async with db_connection.transaction() as conn:
            backfilled = await llm_requests.backfill_index_fields(conn, batch=200)
        if backfilled == 0:
            break
    for prune, counter in ((lambda conn: llm_requests.prune_older(conn, before), "llm_requests"),
                           (llm_requests.prune_empty_routes, "llm_routes")):
        while True:
            async with db_connection.transaction() as conn:
                count = await prune(conn)
            setattr(report, counter, getattr(report, counter) + count)
            if count == 0:
                break
    async with db_connection.transaction() as conn:
        size = await llm_requests.logical_bytes(conn)
    if size <= cap:
        return
    target = cap * 9 // 10
    for _ in range(50):
        async with db_connection.transaction() as conn:
            requests = await llm_requests.prune_oldest(conn, byte_budget=size - target)
        report.llm_requests += requests
        while True:
            async with db_connection.transaction() as conn:
                routes = await llm_requests.prune_empty_routes(conn, grace=False)
            report.llm_routes += routes
            if routes == 0:
                break
        async with db_connection.transaction() as conn:
            size = await llm_requests.logical_bytes(conn)
        if size <= target:
            return
        if not requests:
            break
    logger.warning("housekeeping llm request eviction stopped above target: logical_bytes=%d cap_bytes=%d", size, cap)


async def run_once(runtime_root: Path, now: datetime, *, current_runner: Path | None,
                   commands: CommandRuns | None) -> Report:
    report = Report()
    before = None
    with _step(report, "retention"):
        async with db_connection.transaction() as conn:
            days = await scheduler_settings.run_retention_days(conn)
        before = now - timedelta(days=days)
    if before is not None:
        # Release the transaction between batches so a large backlog does not hold locks for the whole pass.
        for prune, counter in ((db_schedules.prune_runs, "runs"), (db_schedules.prune_notifications, "notifications"),
                               (_prune_expired_scheduled_tasks, "scheduled_tasks")):
            with _step(report, counter):
                while True:
                    async with db_connection.transaction() as conn:
                        count = await prune(conn, before)
                    setattr(report, counter, getattr(report, counter) + count)
                    if count == 0:
                        break

    with _step(report, "llm record events"):
        events_before = now - timedelta(days=LLM_RECORD_EVENTS_RETENTION_DAYS)
        while True:
            async with db_connection.transaction() as conn:
                count = await _prune_llm_record_events(conn, events_before)
            report.llm_record_events += count
            if count == 0:
                break

    with _step(report, "manager events"):
        while True:
            async with db_connection.transaction() as conn:
                count = await manager_events.prune(conn, now - timedelta(days=manager_events.RETENTION_DAYS))
            report.manager_events += count
            if count == 0:
                break

    with _step(report, "channel outbox"):
        report.channel_outbox = await channel_outbox.purge(now)
    if admission.enabled():
        with _step(report, "provider_admission_events"):
            report.provider_admission_events = await provider_admission.prune()
    with _step(report, "skill tombstones"):
        async with db_connection.transaction() as conn:
            from .skill_versions import purge_tombstones

            report.skill_tombstones = await purge_tombstones(conn, now=now)
    with _step(report, "skill proposals"):
        from .skill_proposal_notice import notify_pending
        from .skill_proposals import expire_due

        async with db_connection.transaction() as conn:
            report.skill_proposals_expired = await expire_due(conn, now)
        await notify_pending(now=now)
    with _step(report, "project lessons"):
        from . import memory_lessons
        from ..db import memory_lesson_injection

        if (await memory_lessons.settings_view())["enabled"]:
            report.lessons_expired = await memory_lesson_injection.expire_due(now=now)
            report.lesson_injections = await memory_lesson_injection.purge_logs(now=now)
    with _step(report, "decision snapshots"):
        # Off, nothing writes the table, this cleanup included: rows of an earlier window stay with their task.
        async with db_connection.transaction() as conn:
            snapshots_on = await decision_snapshots.enabled(db=conn)
        while snapshots_on:
            async with db_connection.transaction() as conn:
                count = await decision_snapshots.prune(conn, now - timedelta(days=decision_snapshots.RETENTION_DAYS))
            report.decision_snapshots += count
            if count == 0:
                break

    with _step(report, "proactive bodies"):
        while (count := await proactive_deliveries.clear_bodies(
                now - timedelta(days=proactive_deliveries.BODY_RETENTION_DAYS))):
            report.proactive_bodies += count

    # Delivery writes this table while metrics are off, so the 90-day cleanup follows the rows.
    with _step(report, "proactive deliveries"):
        while True:
            count = await proactive_deliveries.purge(now - timedelta(days=proactive_deliveries.RETENTION_DAYS))
            report.proactive_deliveries += count
            if count == 0:
                break

    with _step(report, "idle checks"):
        while (count := await idle_checks.purge(now - timedelta(days=idle_checks.RETENTION_DAYS))):
            report.idle_checks += count

    with _step(report, "attention acknowledgements"):
        report.attention_acks = await attention_acks.housekeeping(now)
    with _step(report, "llm requests"):
        await _prune_llm_requests(report, now)
    with _step(report, "llm route files"):
        report.llm_route_files = await asyncio.to_thread(prune_route_files, runtime_root / ROUTES_DIR, now)

    with _step(report, "task containers"):
        task_containers.advance()  # queued for the steward: grace periods that ran out take effect
    with _step(report, "chat attachments"):
        report.chat_attachments = await asyncio.to_thread(chat_attachments.prune, runtime_root, now)

    with _step(report, "command logs"):
        # A run commits its open row before creating its log. Snapshot files first so runs starting
        # after the open-row query cannot lose a new log to the size cap.
        logs = await asyncio.to_thread(_log_files, runtime_root / LOGS_DIR)
        async with db_connection.transaction() as conn:
            before = now - timedelta(days=await scheduler_settings.run_retention_days(conn))
            paths = await db_schedules.open_log_paths(conn)
        keep = {runtime_root / path for path in paths}
        report.logs, report.log_bytes = await asyncio.to_thread(
            _prune_logs, runtime_root / LOGS_DIR, logs, before, LOG_TOTAL_MAX_BYTES, keep)
    with _step(report, "run directories"):
        if commands is not None:
            runs = await asyncio.to_thread(_run_directories, runtime_root, now)
            async with db_connection.transaction() as conn:
                states = await db_schedules.run_states(conn, [run["id"] for run in runs])
            closed = [run for run in runs if states.get(run["id"]) not in db_schedules.OPEN_STATUSES]
            report.run_dirs = await asyncio.to_thread(_prune_run_directories, commands, closed, now)
    with _step(report, "runner files"):
        report.runner_files = await asyncio.to_thread(prune_runner_files, runtime_root / RUNNER_DIR, current_runner, now)
    for name in ROTATED:
        with _step(report, f"log rotation {name}"):
            if await asyncio.to_thread(rotate, runtime_root / "logs" / name, at_bytes=ROTATE_AT_BYTES, keep=ROTATE_KEEP):
                report.rotated.append(name)
    logger.info("housekeeping proactive_bodies_cleared=%d runs_deleted=%d notifications_deleted=%d "
                "scheduled_tasks_deleted=%d llm_record_events_deleted=%d manager_events_deleted=%d "
                "decision_snapshots_deleted=%d logs_deleted=%d log_bytes=%d "
                "run_dirs=%d runner_files=%d llm_requests=%d llm_routes=%d llm_route_files=%d chat_attachments=%d "
                "skill_tombstones=%d provider_admission_events=%d rotated=%s failed_steps=%s",
                report.proactive_bodies, report.runs, report.notifications, report.scheduled_tasks,
                report.llm_record_events, report.manager_events, report.decision_snapshots, report.logs,
                report.log_bytes, report.run_dirs, report.runner_files,
                report.llm_requests, report.llm_routes, report.llm_route_files, report.chat_attachments,
                report.skill_tombstones, report.provider_admission_events, ",".join(report.rotated), report.failed_steps)
    return report
