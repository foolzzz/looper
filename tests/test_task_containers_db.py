"""The router's entry points reach the container steward by queue only, and the registry behaves on a real table."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import projects, task_containers
from looper.agents.bus import MessageBus
from looper.agents.message import TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.task_workspaces import TaskWorktree
from looper.agents.tiers.task import Task, TaskRouter
from looper.db import activity as db_activity, projects as db_projects, system_settings, task_containers as registry
from looper.db import task_worktrees, tasks
from tests.db_support import DSN, run_db
from tests.test_task_containers import FakeDocker, view

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
PLANNER = channel_address("planner-stub")


def _envelope(kind: MessageType, **payload: Any) -> MessageEnvelope:
    return MessageEnvelope.create(source=channel_address("web"), target=TASK_ROUTER_ADDRESS, message_type=kind,
                                  payload={"task_id": "task-c", **payload})


async def _setup(pool, tmp_path: Path, monkeypatch, *, registered: bool, status: str, switch: bool, **settings):
    project = await db_projects.create_project(name="Example", pool=pool)
    await tasks.create_task(task_id="task-c", requirement="Build", project_id=project["id"], work_dir=str(tmp_path),
                            status=status, manager_id="manager", pool=pool)
    tree = tmp_path / "task-worktrees" / "task-c"
    tree.mkdir(parents=True)
    await task_worktrees.save(TaskWorktree("task-c", str(tmp_path), "", str(tree), "looper/task-c/task",
                                           "a" * 40).row(), pool=pool)
    if switch:
        await system_settings.put_settings({task_containers.ENABLED_KEY: "true", **settings}, pool=pool)
    docker = FakeDocker([view("mine", directory=str(tree)), view("stack", directory=str(tree), oneoff=False),
                         view("other", directory=str(tmp_path / "task-worktrees" / "task-d"))])
    steward = task_containers.Steward(runtime_root=tmp_path, runner=docker)
    task_containers.install(steward)
    monkeypatch.setattr(task_containers, "_steward", steward)
    steward.start()
    ended = []

    async def on_end(task_id, state):
        ended.append((task_id, state))

    router = TaskRouter(runtime_root=tmp_path, on_task_end=on_end)
    router._bus = MessageBus(runtime_root=tmp_path)
    if registered:
        row = await tasks.get_task("task-c", pool=pool)
        router._tasks["task-c"] = Task.from_row("task-c", row)
        router._planners["task-c"] = SimpleNamespace(agent_address=PLANNER, stop=AsyncMock())
    return router, docker, ended, steward, tree


async def _finish(steward):
    await asyncio.wait_for(steward.drain(), 10)
    await steward.stop()
    task_containers.install(None)


@pytest.mark.parametrize("registered", [True, False], ids=["task in memory", "orphan"])
def test_stop_pauses_the_worktree_containers_and_restart_unpauses_them(monkeypatch, tmp_path, registered):
    async def run(pool):
        router, docker, ended, steward, _ = await _setup(pool, tmp_path, monkeypatch, registered=registered,
                                                         status="running", switch=True)
        await router._handle_stop(_envelope(MessageType.TASK_STOP))
        await asyncio.wait_for(steward.drain(), 10)
        assert ended == [("task-c", "stopped")]
        assert (await tasks.get_task("task-c", pool=pool))["status"] == "stopped"
        assert docker.containers["id-mine"].state == "paused"
        assert docker.containers["id-stack"].state == "running"  # listed, never touched
        assert docker.containers["id-other"].state == "running"
        assert [r["state"] for r in await registry.list_for_task("task-c", pool=pool)] == ["paused"]

        router._tasks.pop("task-c", None)
        monkeypatch.setattr(router, "_assign_task", AsyncMock())
        await router._handle_restart(_envelope(MessageType.TASK_RESTART, mode="continue"))
        await asyncio.wait_for(steward.drain(), 10)
        assert docker.containers["id-mine"].state == "running"
        assert docker.verbs().count("unpause") == 1
        notes = await db_activity.list_activity("task-c", pool=pool)
        assert {n["worker"] for n in notes if n["kind"] == "containers"} == {"looper"}
        await _finish(steward)

    run_db(run, monkeypatch, timeout=30)


def test_stop_returns_before_slow_docker_answers(monkeypatch, tmp_path):
    async def run(pool):
        router, docker, ended, steward, _ = await _setup(pool, tmp_path, monkeypatch, registered=True,
                                                         status="running", switch=True)
        docker.delay = 1.0
        began = time.monotonic()
        await router._handle_stop(_envelope(MessageType.TASK_STOP))
        assert time.monotonic() - began < 0.9  # the stop did not wait for the first Docker answer
        assert ended == [("task-c", "stopped")] and docker.mutations() == []
        docker.delay = 0.0
        await _finish(steward)
        assert docker.containers["id-mine"].state == "paused"

    run_db(run, monkeypatch, timeout=30)


def test_a_full_queue_never_blocks_and_turns_into_a_sweep(monkeypatch, tmp_path):
    async def run(pool):
        steward = task_containers.Steward(runtime_root=tmp_path, runner=FakeDocker(), queue_size=2)
        assert [steward.submit(task_containers.Event.STOP, f"t{i}") for i in range(4)] == [True, True, False, False]
        assert steward._resweep is True

    run_db(run, monkeypatch, timeout=30)


def test_an_ending_task_has_its_containers_stopped(monkeypatch, tmp_path):
    async def run(pool):
        router, docker, ended, steward, _ = await _setup(pool, tmp_path, monkeypatch, registered=True,
                                                         status="running", switch=True)
        await router._task_ended("task-c", "completed")
        await asyncio.wait_for(steward.drain(), 10)
        assert docker.containers["id-mine"].state == "exited" and docker.verbs().count("stop") == 1
        assert docker.containers["id-stack"].state == "running"
        await _finish(steward)

    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("removal", [False, True], ids=["removal off", "removal on"])
def test_delete_task_stops_and_removes_strong_oneoff(monkeypatch, tmp_path, removal):
    async def run(pool):
        settings = {task_containers.REMOVE_AFTER_KEY: "0" if not removal else "7"}
        router, docker, ended, steward, tree = await _setup(pool, tmp_path, monkeypatch, registered=False,
                                                            status="stopped", switch=True, **settings)
        docker.containers["id-mine"] = view("mine", state="paused", directory=str(tree))
        await registry.register("task-c", "id-mine", ownership="strong", state="paused", pool=pool)
        await projects.delete_task("task-c", tmp_path, task_router=router)
        await asyncio.wait_for(steward.drain(), 10)
        assert await tasks.get_task("task-c", pool=pool) is None
        if removal:
            assert "id-mine" not in docker.containers
        else:
            assert docker.containers["id-mine"].state == "exited"
        assert "id-stack" in docker.containers and docker.containers["id-other"].state == "running"
        assert await registry.list_for_task("task-c", pool=pool) == []
        assert not any(flag in call for call in docker.calls for flag in ("-v", "--volumes", "-f", "--force"))
        await _finish(steward)

    run_db(run, monkeypatch, timeout=30)


def test_startup_sweep_reconciles(monkeypatch, tmp_path):
    async def run(pool):
        router, docker, ended, steward, tree = await _setup(pool, tmp_path, monkeypatch, registered=False,
                                                            status="completed", switch=True)
        # the last server paused it for a stop; the task then ended for good while no server ran
        docker.containers["id-mine"] = view("mine", state="paused", directory=str(tree))
        await registry.register("task-c", "id-mine", ownership="strong", state="paused", pool=pool)
        # a task whose row is gone, and a task that runs again
        gone = tmp_path / "task-worktrees" / "task-gone"
        docker.containers["id-gone"] = view("gone", state="paused", directory=str(gone))
        await registry.register("task-gone", "id-gone", ownership="strong", state="paused", pool=pool)
        await task_containers.sweep()
        await asyncio.wait_for(steward.drain(), 10)
        assert docker.containers["id-mine"].state == "exited"
        # The gone task has no grace period: with cleanup on by default its container is removed, never with -v.
        assert "id-gone" not in docker.containers
        assert ["rm", "id-gone"] in docker.calls
        assert not any(flag in call for call in docker.calls for flag in ("-v", "--volumes", "-f", "--force"))
        assert [r["state"] for r in await registry.list_for_task("task-c", pool=pool)] == ["stopped"]
        assert await registry.list_for_task("task-gone", pool=pool) == []

        await tasks.update_task_status("task-c", "running", pool=pool)
        docker.containers["id-mine"] = view("mine", state="paused", directory=str(tree))
        await registry.register("task-c", "id-mine", ownership="strong", state="paused", pool=pool)
        await task_containers.sweep()
        await asyncio.wait_for(steward.drain(), 10)
        assert docker.containers["id-mine"].state == "running"
        await _finish(steward)

    run_db(run, monkeypatch, timeout=30)


def test_switch_off_no_docker_call_any_entry(monkeypatch, tmp_path):
    async def run(pool):
        router, docker, ended, steward, tree = await _setup(pool, tmp_path, monkeypatch, registered=True,
                                                            status="running", switch=False)
        monkeypatch.setattr(router, "_assign_task", AsyncMock())
        await router._handle_stop(_envelope(MessageType.TASK_STOP))
        router._tasks.pop("task-c", None)
        await router._handle_restart(_envelope(MessageType.TASK_RESTART, mode="continue"))
        await router._task_ended("task-c", "completed")
        await steward.handle(task_containers.Event.SEEN, None)
        task_containers.advance()
        await task_containers.sweep()
        steward.submit(task_containers.Event.DELETED, "task-c",
                       roots=await task_containers.capture_roots("task-c", tmp_path))
        await asyncio.wait_for(steward.drain(), 10)
        assert docker.calls == []
        assert await registry.list_for_task("task-c", pool=pool) == []
        assert [n for n in await db_activity.list_activity("task-c", pool=pool) if n["kind"] == "containers"] == []
        await _finish(steward)

    run_db(run, monkeypatch, timeout=30)


def test_delete_task_with_the_switch_off_never_reaches_docker(monkeypatch, tmp_path):
    async def run(pool):
        router, docker, ended, steward, tree = await _setup(pool, tmp_path, monkeypatch, registered=False,
                                                            status="stopped", switch=False)
        await projects.delete_task("task-c", tmp_path, task_router=router)
        await asyncio.wait_for(steward.drain(), 10)
        assert docker.calls == []
        await _finish(steward)

    run_db(run, monkeypatch, timeout=30)


def test_an_unreachable_docker_does_not_keep_the_stop_from_landing(monkeypatch, tmp_path):
    async def run(pool):
        router, docker, ended, steward, _ = await _setup(pool, tmp_path, monkeypatch, registered=True,
                                                         status="running", switch=True)
        docker.down = True
        await router._handle_stop(_envelope(MessageType.TASK_STOP))
        await asyncio.wait_for(steward.drain(), 10)
        assert ended == [("task-c", "stopped")]
        assert (await tasks.get_task("task-c", pool=pool))["status"] == "stopped"
        assert docker.mutations() == []
        notes = [n for n in await db_activity.list_activity("task-c", pool=pool) if n["kind"] == "containers"]
        assert len(notes) == 1 and "could not be read" in notes[0]["summary"]
        await _finish(steward)

    run_db(run, monkeypatch, timeout=30)


def test_a_crashing_steward_event_does_not_keep_the_stop_from_landing_or_stop_the_steward(monkeypatch, tmp_path):
    async def run(pool):
        router, docker, ended, steward, _ = await _setup(pool, tmp_path, monkeypatch, registered=True,
                                                         status="running", switch=True)
        calls = []
        real = steward.handle

        async def handle(event, task_id, **kwargs):
            calls.append(event)
            if len(calls) == 1:
                raise RuntimeError("boom")
            await real(event, task_id, **kwargs)

        monkeypatch.setattr(steward, "handle", handle)
        await router._handle_stop(_envelope(MessageType.TASK_STOP))
        await asyncio.wait_for(steward.drain(), 10)
        assert ended == [("task-c", "stopped")]
        assert (await tasks.get_task("task-c", pool=pool))["status"] == "stopped"
        steward.submit(task_containers.Event.STOP, "task-c")  # the steward carries on with the next event
        await asyncio.wait_for(steward.drain(), 10)
        assert docker.containers["id-mine"].state == "paused"
        await _finish(steward)

    run_db(run, monkeypatch, timeout=30)


def test_the_registry_keeps_a_grace_clock_until_the_state_really_changes(monkeypatch):
    async def run(pool):
        await registry.register("t", "c", ownership="strong", state="pausing", pool=pool)
        first = (await registry.list_for_task("t", pool=pool))[0]
        await registry.register("t", "c", ownership="strong", state="paused", pool=pool)
        paused = (await registry.list_for_task("t", pool=pool))[0]
        assert paused["paused_at"] == first["paused_at"] and paused["stopped_at"] is None
        await registry.register("t", "c", ownership="strong", state="stopped", pool=pool)
        stopped = (await registry.list_for_task("t", pool=pool))[0]
        await registry.register("t", "c", ownership="strong", state="stopped", pool=pool)
        again = (await registry.list_for_task("t", pool=pool))[0]
        assert again["stopped_at"] == stopped["stopped_at"] is not None
        await registry.register("t", "c", ownership="strong", state="running", pool=pool)
        running = (await registry.list_for_task("t", pool=pool))[0]
        assert running["paused_at"] is None and running["stopped_at"] is None
        await registry.register("t", "c", ownership="strong", state="paused", pool=pool)
        assert (await registry.list_for_task("t", pool=pool))[0]["paused_at"] > first["paused_at"]
        await registry.register("t", "gone", ownership="strong", state="removed", pool=pool)
        assert await registry.task_ids(pool=pool) == ["t"]
        await registry.forget("t", ["c"], pool=pool)
        assert [r["container_id"] for r in await registry.list_for_task("t", pool=pool)] == ["gone"]
        with pytest.raises(Exception):
            await registry.register("t", "x", ownership="strong", state="exploded", pool=pool)

    run_db(run, monkeypatch, timeout=30)


def test_the_migration_imports_paused_ids_and_keeps_a_key_it_cannot_read(monkeypatch, caplog):
    from looper.db.migrations import task_containers as migration

    async def run(pool):
        async with pool.acquire() as conn:
            await conn.execute("DROP TABLE task_containers")
            await conn.execute("DELETE FROM schema_migrations WHERE name = $1", migration.name)
            await conn.execute("INSERT INTO system_settings (key, value) VALUES ($1, $2), ($3, $4), ($5, $6)",
                               migration.LEGACY_PREFIX + "task-a", '["id-1", "id-2"]',
                               migration.LEGACY_PREFIX + "task-b", "not json",
                               migration.LEGACY_PREFIX + "task-c", '[""]')
            assert await migration.apply(conn, sql=None, state=None) is True
            assert await migration.apply(conn, sql=None, state=None) is False  # once
        rows = await pool.fetch("SELECT task_id, container_id, state FROM task_containers ORDER BY 1, 2")
        assert [tuple(r) for r in rows] == [("task-a", "id-1", "paused"), ("task-a", "id-2", "paused")]
        kept = await pool.fetch("SELECT key FROM system_settings WHERE key LIKE $1 ORDER BY 1",
                                migration.LEGACY_PREFIX + "%")
        assert [r["key"] for r in kept] == [migration.LEGACY_PREFIX + "task-b", migration.LEGACY_PREFIX + "task-c"]

    run_db(run, monkeypatch, timeout=30)
    assert caplog.text.count("could not be read") >= 2


def test_the_limit_detail_migration_adds_a_nullable_jsonb_column_and_set_limit_outcome_fills_it(monkeypatch):
    from looper.db.migrations import task_containers_limit_detail as migration

    async def run(pool):
        async with pool.acquire() as conn:
            await conn.execute("ALTER TABLE task_containers DROP COLUMN IF EXISTS limit_detail")
            await conn.execute("DELETE FROM schema_migrations WHERE name = $1", migration.name)
            assert await migration.pending(conn)
            assert await migration.apply(conn, sql=None, state=None) is True
            assert await migration.apply(conn, sql=None, state=None) is False  # once
            nullable = await conn.fetchval(
                "SELECT is_nullable FROM information_schema.columns WHERE table_name = 'task_containers' "
                "AND column_name = 'limit_detail'")
            assert nullable == "YES"
        await registry.register("t", "c", ownership="strong", state="running", pool=pool)
        detail = {"cap_bytes": 13 * 1024 ** 3, "usage_bytes": 12 * 1024 ** 3}
        await registry.set_limit_outcome("t", "c", "skipped-over-usage", detail=detail, pool=pool)
        row = (await registry.list_for_task("t", pool=pool))[0]
        assert row["limit_outcome"] == "skipped-over-usage" and row["limit_detail"] == detail
        # an outcome without detail clears the JSONB instead of leaving stale numbers behind
        await registry.set_limit_outcome("t", "c", "applied", pool=pool)
        row = (await registry.list_for_task("t", pool=pool))[0]
        assert row["limit_outcome"] == "applied" and row["limit_detail"] is None

    run_db(run, monkeypatch, timeout=30)
