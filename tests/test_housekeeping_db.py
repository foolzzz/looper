"""Retention on real PostgreSQL, including the scheduler's hourly background pass."""

from contextlib import asynccontextmanager
from datetime import timedelta
import json
import os
import subprocess
from typing import Any

import pytest

from looper.agents import housekeeping, proc_tree, scheduler_settings
from looper.agents.command_runs import CommandRuns
from looper.db import schedules
from tests.db_support import DSN
from tests.schedule_support import ScheduleEnv, run_scheduled

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


async def _runs(env: ScheduleEnv, sid: str, count: int, age: int, *, prefix: str = "old") -> None:
    await env.pool.execute(
        "INSERT INTO schedule_runs (id, schedule_id, scheduled_for, trigger, status, created_at, finished_at) "
        "SELECT $1 || i, $2, $3::timestamptz, 'scheduled', 'completed', "
        "$3::timestamptz + i * interval '1 second', $3::timestamptz + i * interval '1 second' "
        "FROM generate_series(1, $4::int) i", prefix, sid, env.clock.now - timedelta(days=age), count)


def test_retention_keeps_latest_runs_and_open_states_and_nulls_references(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv) -> None:
        sid = (await env.schedule())["schedule_id"]
        await _runs(env, sid, 150, 40)
        await _runs(env, sid, 10, 0, prefix="today")
        await env.pool.execute("UPDATE schedule_runs SET carried_from = 'old1' WHERE id = 'today1'")
        await env.pool.execute(
            "INSERT INTO schedule_runs (id, schedule_id, scheduled_for, trigger, status, created_at) "
            "SELECT status, $1, $2, 'scheduled', status, $2 FROM unnest($3::text[]) status",
            sid, env.clock.now - timedelta(days=41), list(schedules.OPEN_STATUSES))
        await env.pool.execute(
            "INSERT INTO schedule_notifications (id, schedule_id, run_id, kind, text, status, created_at) "
            "VALUES ('old-note', $1, 'old1', 'run', '', 'dashboard', $2), "
            "('fresh-note', $1, 'old1', 'run', '', 'dashboard', $3)",
            sid, env.clock.now - timedelta(days=40), env.clock.now)
        report = await housekeeping.run_once(env.runtime_root, env.clock.now, current_runner=None, commands=None)
        assert (report.runs, report.notifications) == (60, 1)
        assert await env.pool.fetchval("SELECT count(*) FROM schedule_runs WHERE status = 'completed'") == 100
        assert await schedules.run_states(env.pool, [*schedules.OPEN_STATUSES, "old1"]) == {
            state: state for state in schedules.OPEN_STATUSES}
        assert await env.pool.fetchval("SELECT carried_from FROM schedule_runs WHERE id = 'today1'") is None
        assert await env.pool.fetchval("SELECT run_id FROM schedule_notifications WHERE id = 'fresh-note'") is None
        assert (await housekeeping.run_once(env.runtime_root, env.clock.now,
                                            current_runner=None, commands=None)).runs == 0

    run_scheduled(test, monkeypatch, tmp_path)


def test_configured_retention_and_open_log_protection(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv) -> None:
        sid = (await env.schedule())["schedule_id"]
        await _runs(env, sid, 102, 8)
        await scheduler_settings.update({"run_retention_days": 7})
        log = env.runtime_root / "logs" / "schedules" / sid / "open.log"
        log.parent.mkdir(parents=True)
        log.write_bytes(b"active")
        stamp = (env.clock.now - timedelta(days=40)).timestamp()
        os.utime(log, (stamp, stamp))
        await env.pool.execute("UPDATE schedule_runs SET status = 'running', finished_at = NULL, log_path = $1 "
                               "WHERE id = 'old1'", str(log.relative_to(env.runtime_root)))
        monkeypatch.setattr(housekeeping, "LOG_TOTAL_MAX_BYTES", 1)
        report = await housekeeping.run_once(env.runtime_root, env.clock.now, current_runner=None, commands=None)
        assert report.runs == 1 and report.logs == 0 and log.read_bytes() == b"active"
        assert await schedules.open_log_paths(env.pool) == {str(log.relative_to(env.runtime_root))}

    run_scheduled(test, monkeypatch, tmp_path)


def test_retention_keeps_unhanded_gate_output(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv) -> None:
        sid = (await env.schedule())["schedule_id"]
        await _runs(env, sid, 2, 45)
        await env.pool.execute(
            "UPDATE schedule_runs SET status = 'failed', gate_output = 'unfinished input', "
            "carried_on = (id = 'old2') WHERE schedule_id = $1", sid)
        await _runs(env, sid, 100, 0, prefix="today")
        report = await housekeeping.run_once(env.runtime_root, env.clock.now, current_runner=None, commands=None)
        assert report.runs == 1
        assert await schedules.run_states(env.pool, ["old1", "old2"]) == {"old1": "failed"}
        assert [run["id"] for run in await schedules.unhanded_runs(env.pool, sid)] == ["old1"]

    run_scheduled(test, monkeypatch, tmp_path)


def test_pruning_is_batched(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv) -> None:
        sid = (await env.schedule())["schedule_id"]
        await _runs(env, sid, 5101, 40)
        async with env.pool.acquire() as conn, conn.transaction():
            before = env.clock.now - timedelta(days=30)
            assert await schedules.prune_runs(conn, before) == 5000
            assert await schedules.prune_runs(conn, before) == 1
            assert await schedules.prune_runs(conn, before) == 0
            await conn.execute(
                "INSERT INTO schedule_notifications (id, schedule_id, kind, text, status, created_at) "
                "SELECT 'note' || i, $1, 'run', '', 'dashboard', $2 FROM generate_series(1, 5001) i",
                sid, env.clock.now - timedelta(days=40))
            assert await schedules.prune_notifications(conn, before) == 5000
        report = await housekeeping.run_once(env.runtime_root, env.clock.now, current_runner=None, commands=None)
        assert report.notifications == 1

    run_scheduled(test, monkeypatch, tmp_path)


def test_run_directories_are_removed_only_after_the_runner_is_gone(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv) -> None:
        sid = (await env.schedule())["schedule_id"]
        await _runs(env, sid, 2, 1)
        await env.pool.execute("UPDATE schedule_runs SET status = 'running', finished_at = NULL WHERE id = 'old2'")
        root = env.runtime_root / ".local" / "command-runs"
        for run_id in ("old1", "old2", "orphan", "live-orphan"):
            directory = root / run_id
            directory.mkdir(parents=True)
            (directory / "spec.json").write_text("{}")
            stamp = (env.clock.now - timedelta(days=1)).timestamp()
            os.utime(directory, (stamp, stamp))
        # The test process is a real, live identity; no extra process is needed.
        (root / "live-orphan" / "runner.json").write_text(json.dumps({
            "runner_pid": os.getpid(), "runner_started": proc_tree._start_time(os.getpid())}))
        report = await housekeeping.run_once(env.runtime_root, env.clock.now,
                                            current_runner=None, commands=CommandRuns(env.runtime_root))
        assert report.run_dirs == 2
        assert {path.name for path in root.iterdir()} == {"old2", "live-orphan"}

    run_scheduled(test, monkeypatch, tmp_path)


def test_new_logs_after_the_candidate_snapshot_are_not_pruned(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv) -> None:
        sid = (await env.schedule())["schedule_id"]
        await _runs(env, sid, 2, 0)
        root = env.runtime_root / "logs" / "schedules" / sid
        root.mkdir(parents=True)
        (root / "old1.log").write_bytes(b"already above the cap")
        await env.pool.execute(
            "UPDATE schedule_runs SET status = 'running', finished_at = NULL, log_path = $1 WHERE id = 'old1'",
            str((root / "old1.log").relative_to(env.runtime_root)))
        read_open = schedules.open_log_paths

        async def start_during_cleanup(conn):
            paths = await read_open(conn)
            await env.pool.execute(
                "UPDATE schedule_runs SET status = 'running', finished_at = NULL, log_path = $1 WHERE id = 'old2'",
                str((root / "old2.log").relative_to(env.runtime_root)))
            (root / "old2.log").write_bytes(b"new active output")
            return paths

        monkeypatch.setattr(schedules, "open_log_paths", start_during_cleanup)
        monkeypatch.setattr(housekeeping, "LOG_TOTAL_MAX_BYTES", 1)
        report = await housekeeping.run_once(env.runtime_root, env.clock.now, current_runner=None, commands=None)
        assert report.logs == 0 and (root / "old2.log").read_bytes() == b"new active output"

    run_scheduled(test, monkeypatch, tmp_path)


def test_process_probe_failure_keeps_run_directories_and_continues_cleanup(monkeypatch, tmp_path, caplog):
    async def test(env: ScheduleEnv) -> None:
        directory = env.runtime_root / ".local" / "command-runs" / "orphan"
        directory.mkdir(parents=True)
        (directory / "spec.json").write_text("{}")
        (directory / "runner.json").write_text(json.dumps({
            "runner_pid": os.getpid(), "runner_started": proc_tree._start_time(os.getpid())}))
        runner = env.runtime_root / housekeeping.RUNNER_DIR / "runner-old.py"
        runner.parent.mkdir(parents=True, exist_ok=True)
        runner.write_text("old runner")
        stamp = (env.clock.now - timedelta(days=40)).timestamp()
        os.utime(runner, (stamp, stamp))
        for name in housekeeping.ROTATED:
            log = env.runtime_root / "logs" / name
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("wb") as output:
                output.truncate(housekeeping.ROTATE_AT_BYTES + 1)

        def fail_probe(*args, **kwargs):
            return subprocess.CompletedProcess(args[0], 1, stdout="", stderr="ps unavailable")

        monkeypatch.setattr(subprocess, "run", fail_probe)
        with caplog.at_level("INFO", logger=housekeeping.__name__):
            report = await housekeeping.run_once(env.runtime_root, env.clock.now,
                                                current_runner=None, commands=CommandRuns(env.runtime_root))
        assert directory.is_dir() and report.run_dirs == 0
        assert report.runner_files == 1 and not runner.exists()
        assert report.rotated == list(housekeeping.ROTATED)
        for name in housekeeping.ROTATED:
            log = env.runtime_root / "logs" / name
            assert log.stat().st_size == 0
            assert log.with_suffix(".log.1").stat().st_size == housekeeping.ROTATE_AT_BYTES + 1
        assert set(report.failed_steps) == {"run directories"}
        assert "ps exited with status 1" in report.failed_steps["run directories"]
        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "run directories" in warnings[0].message and "ps exited with status 1" in warnings[0].message
        assert "failed_steps=" in caplog.records[-1].message and "run directories" in caplog.records[-1].message

    run_scheduled(test, monkeypatch, tmp_path)


@pytest.mark.parametrize(("step", "module", "function"), [
    ("runs", schedules, "prune_runs"),
    ("notifications", schedules, "prune_notifications"),
    ("command logs", schedules, "open_log_paths"),
    ("run directories", schedules, "run_states"),
    ("runner files", housekeeping, "prune_runner_files"),
    ("log rotation serve.log", housekeeping, "rotate"),
])
def test_each_failed_step_leaves_the_other_cleanup_steps_running(monkeypatch, tmp_path, caplog, step, module, function):
    async def test(env: ScheduleEnv) -> None:
        sid = (await env.schedule())["schedule_id"]
        await _runs(env, sid, 101, 40)
        await env.pool.execute(
            "INSERT INTO schedule_notifications (id, schedule_id, kind, text, status, created_at) "
            "VALUES ('old-note', $1, 'run', '', 'dashboard', $2)", sid, env.clock.now - timedelta(days=40))
        log = env.runtime_root / housekeeping.LOGS_DIR / sid / "old.log"
        directory = env.runtime_root / housekeeping.RUNS_DIR / "orphan"
        runner = env.runtime_root / housekeeping.RUNNER_DIR / "runner-old.py"
        rotation = env.runtime_root / "logs" / "serve.log"
        probe_rotation = env.runtime_root / "logs" / "probe.log"
        for path in (log, directory / "spec.json", runner, rotation, probe_rotation):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("expired")
            stamp = (env.clock.now - timedelta(days=40)).timestamp()
            os.utime(path, (stamp, stamp))
        os.utime(directory, (stamp, stamp))
        monkeypatch.setattr(housekeeping, "ROTATE_AT_BYTES", 4)

        rotate = housekeeping.rotate

        def fail(*args, **kwargs):
            if function == "rotate" and args[0].name != "serve.log":
                return rotate(*args, **kwargs)
            raise OSError("cleanup unavailable")

        async def fail_async(*args, **kwargs):
            fail()

        monkeypatch.setattr(module, function, fail_async if module is schedules else fail)
        report = await housekeeping.run_once(env.runtime_root, env.clock.now,
                                            current_runner=None, commands=CommandRuns(env.runtime_root))
        assert report.failed_steps == {step: "OSError: cleanup unavailable"}
        assert report.runs == (0 if step == "runs" else 1)
        assert report.notifications == (0 if step == "notifications" else 1)
        assert await env.pool.fetchval("SELECT count(*) FROM schedule_runs") == (101 if step == "runs" else 100)
        assert await env.pool.fetchval("SELECT count(*) FROM schedule_notifications") == (1 if step == "notifications" else 0)
        assert report.logs == (0 if step == "command logs" else 1)
        assert log.exists() == (step == "command logs")
        assert report.run_dirs == (0 if step == "run directories" else 1)
        assert directory.exists() == (step == "run directories")
        assert report.runner_files == (0 if step == "runner files" else 1)
        assert runner.exists() == (step == "runner files")
        assert report.rotated == (["probe.log"] if step == "log rotation serve.log" else ["serve.log", "probe.log"])
        assert rotation.read_text() == ("expired" if step == "log rotation serve.log" else "")
        assert probe_rotation.read_text() == "" and probe_rotation.with_suffix(".log.1").read_text() == "expired"
        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert len(warnings) == 1 and step in warnings[0].message and "cleanup unavailable" in warnings[0].message

    run_scheduled(test, monkeypatch, tmp_path)


@pytest.mark.parametrize("failure", ["read", "commit"])
def test_failed_retention_step_skips_both_prunes(monkeypatch, tmp_path, failure):
    async def test(env: ScheduleEnv) -> None:
        sid = (await env.schedule())["schedule_id"]
        await _runs(env, sid, 101, 40)
        await env.pool.execute(
            "INSERT INTO schedule_notifications (id, schedule_id, kind, text, status, created_at) "
            "VALUES ('old-note', $1, 'run', '', 'dashboard', $2)", sid, env.clock.now - timedelta(days=40))
        read_retention = scheduler_settings.run_retention_days
        reads = 0
        prunes = []

        async def fail_first_read(conn):
            nonlocal reads
            reads += 1
            if reads == 1 and failure == "read":
                raise OSError("retention unavailable")
            return await read_retention(conn)

        transaction = housekeeping.db_connection.transaction
        transactions = 0

        @asynccontextmanager
        async def fail_first_commit():
            nonlocal transactions
            transactions += 1
            first = transactions == 1
            async with transaction() as conn:
                yield conn
            if first:
                raise OSError("retention unavailable")

        async def record_prune(*args):
            prunes.append(args)
            return 0

        monkeypatch.setattr(scheduler_settings, "run_retention_days", fail_first_read)
        if failure == "commit":
            monkeypatch.setattr(housekeeping.db_connection, "transaction", fail_first_commit)
        monkeypatch.setattr(schedules, "prune_runs", record_prune)
        monkeypatch.setattr(schedules, "prune_notifications", record_prune)
        report = await housekeeping.run_once(env.runtime_root, env.clock.now, current_runner=None, commands=None)
        assert report.failed_steps == {"retention": "OSError: retention unavailable"}
        assert reads == 2 and prunes == []
        assert report.runs == report.notifications == 0
        assert await env.pool.fetchval("SELECT count(*) FROM schedule_runs") == 101
        assert await env.pool.fetchval("SELECT count(*) FROM schedule_notifications") == 1

    run_scheduled(test, monkeypatch, tmp_path)


def test_scheduler_runs_housekeeping_hourly_and_reports_failures(monkeypatch, tmp_path, caplog):
    async def test(env: ScheduleEnv) -> None:
        log = env.runtime_root / "logs" / "serve.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(housekeeping, "ROTATE_AT_BYTES", 4)
        log.write_text("first")
        await env.scheduler.tick()
        await env.scheduler.idle()
        assert log.read_bytes() == b"" and log.with_suffix(".log.1").read_text() == "first"
        log.write_text("second")
        await env.scheduler.tick()
        await env.scheduler.idle()
        assert log.read_text() == "second"
        env.clock.now += housekeeping.INTERVAL
        await env.scheduler.tick()
        await env.scheduler.idle()
        assert log.read_bytes() == b""

        async def fail(*args: Any, **kwargs: Any) -> None:
            raise OSError("cleanup failed")

        monkeypatch.setattr(housekeeping, "run_once", fail)
        env.clock.now += housekeeping.INTERVAL
        await env.scheduler.tick()
        await env.scheduler.idle()
        assert "cleanup failed" in caplog.text
        assert not env.scheduler._background

    run_scheduled(test, monkeypatch, tmp_path)


def test_idle_checks_are_kept_ninety_days(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv) -> None:
        for days, state in ((91, "silent"), (89, "silent"), (200, "running")):
            await env.pool.execute(
                "INSERT INTO idle_checks (manager_id, local_date, items, state, finished_at, channel_id, chat, "
                "created_at) VALUES ('manager', $1, '[{}]'::jsonb, $2, CASE WHEN $2::text = 'running' THEN NULL ELSE $3::timestamptz END, "
                "'channel-lark', 'ou_synthetic', $3)", (env.clock.now - timedelta(days=days)).date(), state,
                env.clock.now - timedelta(days=days))
        report = await housekeeping.run_once(env.runtime_root, env.clock.now, current_runner=None, commands=None)
        assert report.idle_checks == 1 and not report.failed_steps
        assert sorted([row["state"] for row in await env.pool.fetch("SELECT state FROM idle_checks")]) == [
            "running", "silent"]

    run_scheduled(test, monkeypatch, tmp_path)


def test_prune_expired_scheduled_tasks_skips_active_worktrees_and_unremoved_step_workspaces(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv) -> None:
        old = env.clock.now - timedelta(days=90)
        await env.pool.execute("INSERT INTO projects (id, name) VALUES ('project-wt', 'WT project')")
        await env.pool.execute(
            "INSERT INTO schedules (id, project_id, name, cron, timezone, requirement, kind) "
            "VALUES ('sched-wt', 'project-wt', 'WT', '0 9 * * *', 'UTC', 'Check', 'agent')"
        )
        for tid, status in (
            ("t-active-wt", "failed"),
            ("t-unremoved-sw", "failed"),
            ("t-cleanable", "completed"),
        ):
            await env.pool.execute(
                "INSERT INTO tasks (id, project_id, schedule_id, requirement, status, created_at, updated_at, completed_at) "
                "VALUES ($1, 'project-wt', 'sched-wt', 'Check', $2, $3, $3, $3)",
                tid, status, old,
            )
        # 1. Active task worktree -> must NOT be pruned.
        await env.pool.execute(
            "INSERT INTO task_worktrees (task_id, repo_dir, path, branch, base_commit, state) "
            "VALUES ('t-active-wt', '/repo', '/wt/active', 'looper/t-active-wt', 'abc123', 'active')"
        )
        # 2. Unremoved step workspace -> must NOT be pruned.
        await env.pool.execute(
            "INSERT INTO task_steps (id, task_id, step_index, instruction, status) "
            "VALUES ('s-unremoved', 't-unremoved-sw', 0, 'step', 'failed')"
        )
        await env.pool.execute(
            "INSERT INTO step_workspaces (task_id, step_id, repo_dir, target_branch, path, branch, base_commit, state, merge_error) "
            "VALUES ('t-unremoved-sw', 's-unremoved', '/repo', 'main', '/wt/step', 'looper/s-unremoved', 'abc123', 'unmerged', 'conflict')"
        )
        # 3. Removed task worktree + removed step workspace -> safe to prune.
        await env.pool.execute(
            "INSERT INTO task_worktrees (task_id, repo_dir, path, branch, base_commit, state, removed_at) "
            "VALUES ('t-cleanable', '/repo', '/wt/clean', 'looper/t-cleanable', 'abc123', 'removed', $1)", old
        )
        await env.pool.execute(
            "INSERT INTO task_steps (id, task_id, step_index, instruction, status) "
            "VALUES ('s-clean', 't-cleanable', 0, 'step', 'completed')"
        )
        await env.pool.execute(
            "INSERT INTO step_workspaces (task_id, step_id, repo_dir, target_branch, path, branch, base_commit, state, removed_at) "
            "VALUES ('t-cleanable', 's-clean', '/repo', 'main', '/wt/step-clean', 'looper/s-clean', 'abc123', 'merged', $1)", old
        )

        async with env.pool.acquire() as conn, conn.transaction():
            deleted = await housekeeping._prune_expired_scheduled_tasks(conn, env.clock.now - timedelta(days=30))
        assert deleted == 1
        remaining = sorted(row["id"] for row in await env.pool.fetch("SELECT id FROM tasks WHERE schedule_id = 'sched-wt'"))
        assert remaining == ["t-active-wt", "t-unremoved-sw"]

    run_scheduled(test, monkeypatch, tmp_path)
