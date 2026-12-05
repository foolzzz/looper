"""A drain does not wait for a subscription run that is waiting for a model slot, and the gate counter always
returns to zero."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from looper.agents.drain import DrainScope, DrainState
from looper.agents.scheduler import Scheduler
from tests.db_support import DSN, until
from tests.schedule_support import ScheduleEnv, run_scheduled
from tests.subscription_support import (
    Poster, add, confirm, cursor, latest, lark_targets, minutes_ago, processor_says, scheduler_with, started,
)

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


@pytest.mark.parametrize("drain_twice", [False, True])
def test_a_subscription_run_waiting_for_a_slot_does_not_block_the_drain(monkeypatch: pytest.MonkeyPatch,
                                                                       tmp_path: Path, drain_twice: bool) -> None:
    fake = processor_says(monkeypatch)

    async def test(env: ScheduleEnv) -> None:
        await lark_targets(env.pool)
        poster = Poster()
        drain = DrainState()
        scheduler = scheduler_with(env, poster=poster)
        scheduler = env.scheduler = Scheduler(bus=env.bus, clock=env.clock, sender=None, drain=drain,
                                              day_zone="America/Los_Angeles", runtime_root=env.runtime_root,
                                              poster=poster)
        scheduler._commands.prepare()
        drain.add_source(scheduler.drain_waiting)
        sid = await started(env)
        await confirm(env, sid)
        await add(env.pool, "report", sent_at=minutes_ago(env, 5))
        before = await cursor(env, sid)
        waiting = asyncio.Event()

        async def wait_for_a_slot() -> None:
            waiting.set()
            await asyncio.Event().wait()  # the processor's admission gives no slot while it drains or is paused

        fake.during = wait_for_a_slot
        await env.due(sid)
        try:
            await scheduler.tick()
            await asyncio.wait_for(waiting.wait(), 5)
            assert (await latest(env, sid))["status"] == "running"
            for _ in range(2 if drain_twice else 1):
                drain.begin(DrainScope.RUNS)
                snapshot = drain.snapshot()
                assert snapshot["waiting"]["gates"] == 0
                assert snapshot["phase"] == "drained"
                if drain_twice:
                    drain.cancel()
        finally:
            await scheduler.stop()

        # The restart settles what the stopped server left, without moving the cursor.
        run = await latest(env, sid)
        assert run["status"] == "running"
        await env.pool.execute("UPDATE schedule_runs SET runner_pid = 999999, runner_started = 'dead server' "
                               "WHERE id = $1", run["id"])
        restarted = scheduler_with(env, poster=poster)
        await restarted.tick()
        await restarted.idle()
        assert (await latest(env, sid))["status"] == "interrupted"
        assert await cursor(env, sid) == before
        assert poster.sent == []
        await restarted.stop()

    run_scheduled(test, monkeypatch, tmp_path)


@pytest.mark.parametrize("how", ["raises", "times_out", "cancelled_before_start", "cancelled_mid_run"])
def test_the_gate_counter_returns_to_zero(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, how: str) -> None:
    async def test(env: ScheduleEnv) -> None:
        scheduler = scheduler_with(env)
        started_job = asyncio.Event()

        async def job() -> None:
            started_job.set()
            if how == "raises":
                raise RuntimeError("synthetic failure")
            if how == "times_out":
                async with asyncio.timeout(0.05):
                    await asyncio.Event().wait()
            await asyncio.Event().wait()

        scheduler._spawn(job(), gate=True)
        assert scheduler.drain_waiting()["gates"] == 1
        if how == "cancelled_before_start":
            task, = scheduler._background
            task.cancel()  # in the same loop iteration: the job's first step never runs
            await asyncio.gather(task, return_exceptions=True)
            assert not started_job.is_set()
        else:
            await asyncio.wait_for(started_job.wait(), 5)
            if how == "cancelled_mid_run":
                await scheduler.stop()
        await until(lambda: scheduler.drain_waiting()["gates"] == 0, timeout=5)
        await scheduler.stop()
        assert scheduler.drain_waiting()["gates"] == 0

    run_scheduled(test, monkeypatch, tmp_path)
