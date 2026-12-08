"""Run ownership across PostgreSQL task restarts."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from looper.agents import body_delivery
from looper.agents.delivery_state import PartOutcome
from looper.agents.tiers.planner import PlanStep, PlannerAgent, TaskPlan
from looper.db import task_delivery, tasks
from tests.db_support import run_db


TASK = "body-task"
BODY = "x" * 4001


async def seed(pool):
    await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Project')")
    await tasks.create_task(task_id=TASK, requirement="Write the report", project_id="p", status="failed",
                            origin_channel_id="channel-telegram", chat_id="7", chat_kind="chat")
    await pool.execute("""
        INSERT INTO task_steps (id, task_id, step_index, instruction, status, result)
        VALUES ('step', $1, 1, 'Write the report', 'verified', jsonb_build_object('summary', $2::text))
        """, TASK, BODY)


@asynccontextmanager
async def started(runtime_root):
    agent = PlannerAgent(task_id=TASK, runtime_root=runtime_root)
    agent._message_loop = AsyncMock()
    agent._supervise_loop = AsyncMock()
    agent._idle_loop = AsyncMock()
    agent._body_sender = AsyncMock(return_value=PartOutcome.SENT)
    row = await tasks.get_task(TASK)
    await agent.start(AsyncMock(), run_no=row["run_no"])
    try:
        yield agent
    finally:
        await agent.stop()


def plan():
    return TaskPlan("plan", "", "Write the report", "", steps=[
        PlanStep("step", 1, "Write the report", status="verified", result={"summary": BODY}),
    ])


async def restart(conn, *, keep_steps, expected_status=None):
    assert await tasks.reset_task_for_restart(TASK, keep_steps=keep_steps, expected_status=expected_status,
                                              pool=conn, notify=False)
    row = await conn.fetchrow("SELECT run_no, delivery, result_summary FROM tasks WHERE id = $1", TASK)
    assert (row["run_no"], row["delivery"], row["result_summary"]) == (2, None, None)
    assert await conn.fetchval("SELECT count(*) FROM task_steps WHERE task_id = $1", TASK) == int(keep_steps)


def test_old_planner_cannot_start_body_delivery_after_restart(tmp_path, monkeypatch):
    async def check(pool):
        claim = AsyncMock(wraps=task_delivery.write_delivery)
        monkeypatch.setattr(task_delivery, "write_delivery", claim)
        async with started(tmp_path) as old:
            await restart(pool, keep_steps=True)
            assert (await body_delivery.prepare(old, plan())).blocked
            old._body_sender.assert_not_awaited()
            claim.assert_not_awaited()
            assert (await pool.fetchrow("SELECT delivery FROM tasks WHERE id = $1", TASK))["delivery"] is None
        async with started(tmp_path) as new:
            assert not (await body_delivery.prepare(new, plan())).blocked
            assert new._body_sender.await_count
            assert all(f":{TASK}:2:" in call.kwargs["key"] for call in new._body_sender.await_args_list)

    run_db(check, monkeypatch, setup=seed)


def race(tmp_path, monkeypatch, *, keep_steps):
    async def check(pool):
        arrived, release = asyncio.Event(), asyncio.Event()
        read = task_delivery.load_delivery_inputs

        async def paused(*args):
            snapshot = await read(*args)
            arrived.set()
            await release.wait()
            return snapshot

        monkeypatch.setattr(task_delivery, "load_delivery_inputs", paused)
        async with pool.acquire() as other, started(tmp_path) as agent:
            pending = asyncio.create_task(body_delivery.prepare(agent, plan()))
            try:
                async with asyncio.timeout(5):
                    await arrived.wait()
                    await restart(other, keep_steps=keep_steps, expected_status="failed")
            finally:
                release.set()
                prepared = await pending
            assert prepared.blocked
            agent._body_sender.assert_not_awaited()
            row = await pool.fetchrow("SELECT delivery, result_summary FROM tasks WHERE id = $1", TASK)
            assert row["delivery"] is None
            assert row["result_summary"] is None

    run_db(check, monkeypatch, setup=seed)


def test_restart_between_body_and_run_reads_cannot_claim_old_body_as_new(tmp_path, monkeypatch):
    race(tmp_path, monkeypatch, keep_steps=True)


@pytest.mark.parametrize("expected_status", [None, "failed"])
def test_start_over_does_not_use_deleted_steps_from_memory(tmp_path, monkeypatch, expected_status):
    async def check(pool):
        async with started(tmp_path) as old:
            await restart(pool, keep_steps=False, expected_status=expected_status)
            assert (await body_delivery.prepare(old, plan())).blocked
            old._body_sender.assert_not_awaited()
        async with started(tmp_path) as new:
            prepared = await body_delivery.prepare(new, plan())
            assert prepared.record is None
            assert not prepared.blocked
            new._body_sender.assert_not_awaited()

    run_db(check, monkeypatch, setup=seed)


def test_start_over_between_body_and_run_reads_drops_deleted_body(tmp_path, monkeypatch):
    race(tmp_path, monkeypatch, keep_steps=False)


def test_invalid_startup_run_cannot_own_a_stored_body(tmp_path, monkeypatch):
    async def check(pool):
        await pool.execute("UPDATE tasks SET run_no = 0 WHERE id = $1", TASK)
        async with started(tmp_path) as agent:
            assert (await body_delivery.prepare(agent, plan())).blocked
            agent._body_sender.assert_not_awaited()

    run_db(check, monkeypatch, setup=seed)


@pytest.mark.parametrize("expected_status", [None, "failed"])
def test_start_over_rolls_back_step_deletion_when_run_update_fails(monkeypatch, expected_status):
    import asyncpg

    async def check(pool):
        await pool.execute("""
            ALTER TABLE tasks ADD CHECK (run_no = 1)
            """)
        with pytest.raises(asyncpg.CheckViolationError):
            await tasks.reset_task_for_restart(TASK, expected_status=expected_status, notify=False)
        snapshot = await task_delivery.load_delivery_inputs(TASK)
        assert (snapshot["run_no"], snapshot["summary"]) == (1, BODY)

    run_db(check, monkeypatch, setup=seed, fresh=True)
