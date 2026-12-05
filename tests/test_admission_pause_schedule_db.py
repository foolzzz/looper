"""Account admission's holds on scheduled firings, on a disposable database.

A paused background lane or a frozen account leaves the firing due with a typed usage hold: no task, no Planner,
no run timeout. When the hold lifts the latest occurrence fires as scheduled. Synthetic windows only.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tests.db_support import DSN
from tests.schedule_support import ScheduleEnv, run_scheduled

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

BUILTIN = "prov-claude-subscription"


async def _settle() -> None:
    for _ in range(8):
        await asyncio.sleep(0)


async def _admission(env: ScheduleEnv, monkeypatch: pytest.MonkeyPatch, *, active: bool = True):
    from looper.agents import admission, usage_windows
    from looper.db import system_settings

    await system_settings.put_settings({"engine.limit_signals.enabled": "true"}, pool=env.pool)
    usage_windows.clear_cache()
    controller = admission.Controller(now=env.clock)
    controller.active = active
    monkeypatch.setattr(admission, "_controller", controller)
    alert = AsyncMock()
    monkeypatch.setattr(admission, "_pause_alert", alert)
    monkeypatch.setattr(admission, "_freeze_alert", AsyncMock())
    return controller, alert


async def _window(env: ScheduleEnv, *, utilization: float, resets_at: datetime, name: str = "seven_day") -> None:
    from looper.db import provider_limits

    await provider_limits.upsert(BUILTIN, name, {
        "status": "warning", "utilization": utilization, "source": "claude_stream",
        "observed_at": env.clock.now - timedelta(minutes=1), "resets_at": resets_at}, pool=env.pool)


async def _hold(env: ScheduleEnv, sid: str) -> dict | None:
    view = (await env.ok("POST", "/api/v1/schedule_admin/get", {"schedule_id": sid}))["schedule"]
    return view.get("usage_hold")


def test_a_paused_lane_defers_the_firing_alerts_once_and_fires_it_after_the_pause(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        from looper.agents import usage_windows

        controller, alert = await _admission(env, monkeypatch)
        try:
            sid = (await env.enabled())["schedule_id"]
            await env.due(sid)
            resets = env.clock.now + timedelta(hours=2)
            await _window(env, utilization=0.95, resets_at=resets)
            next_at = await env.pool.fetchval("SELECT next_fire_at FROM schedules WHERE id = $1", sid)
            for _ in range(3):
                await env.scheduler.tick()
                await _settle()
            assert await env.runs(sid) == [] and env.bus.of("task_start") == []
            assert await env.pool.fetchval("SELECT count(*) FROM tasks") == 0
            row = await env.pool.fetchrow("SELECT last_fired_at, next_fire_at FROM schedules WHERE id = $1", sid)
            assert row["last_fired_at"] is None and row["next_fire_at"] == next_at
            hold = await _hold(env, sid)
            assert hold["reason"] == "high_utilization" and hold["window"] == "seven_day" and hold["reset_known"]
            assert datetime.fromisoformat(hold["until"]) == resets
            alert.assert_awaited_once()
            assert alert.await_args.kwargs | {"started": None} == {
                "paused": True, "window": "seven_day", "utilization": 0.95, "resets_at": resets,
                "started": None, "deferred": 1, "waiting": 0}

            env.clock.now = resets + timedelta(seconds=1)
            await env.scheduler.tick()
            await _settle()
            [run] = await env.runs(sid)
            assert run["trigger"] == "scheduled" and len(env.bus.of("task_start")) == 1
            # The run's timeout counts from this firing, not from the time it was held.
            fired = await env.pool.fetchval("SELECT fired_at FROM schedule_runs WHERE id = $1", run["run_id"])
            assert fired == env.clock.now
            assert await _hold(env, sid) is None
            assert [call.kwargs["paused"] for call in alert.await_args_list] == [True, False]
            assert alert.await_args.kwargs["deferred"] == 1
        finally:
            await controller.stop()
            usage_windows.clear_cache()

    run_scheduled(test, monkeypatch, tmp_path)


@pytest.mark.parametrize("active,utilization", [(False, 0.95), (True, 0.94)], ids=["admission-off", "below"])
def test_without_a_pause_the_firing_starts_at_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                   active: bool, utilization: float) -> None:
    async def test(env: ScheduleEnv) -> None:
        from looper.agents import usage_windows

        controller, alert = await _admission(env, monkeypatch, active=active)
        try:
            sid = (await env.enabled())["schedule_id"]
            await env.due(sid)
            await _window(env, utilization=utilization, resets_at=env.clock.now + timedelta(hours=2))
            await env.scheduler.tick()
            await _settle()
            assert len(await env.runs(sid)) == 1 and len(env.bus.of("task_start")) == 1
            assert await _hold(env, sid) is None
            alert.assert_not_awaited()
        finally:
            await controller.stop()
            usage_windows.clear_cache()

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_frozen_account_defers_the_firing_until_its_reset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        from looper.agents import admission, usage_windows

        controller, alert = await _admission(env, monkeypatch)
        try:
            sid = (await env.enabled())["schedule_id"]
            await env.due(sid)
            resets = env.clock.now + timedelta(hours=1)
            await controller.transition(BUILTIN, admission.QuotaFailure(resets, None))
            await env.scheduler.tick()
            await _settle()
            assert await env.runs(sid) == [] and env.bus.of("task_start") == []
            hold = await _hold(env, sid)
            assert hold["reason"] == "quota_failure" and datetime.fromisoformat(hold["until"]) == resets
            alert.assert_not_awaited()

            env.clock.now = resets + timedelta(seconds=61)
            await env.scheduler.tick()
            await _settle()
            [run] = await env.runs(sid)
            assert run["trigger"] == "scheduled" and len(env.bus.of("task_start")) == 1
        finally:
            await controller.stop()
            usage_windows.clear_cache()

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_queued_firing_waits_for_the_pause_too(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        from looper.agents import usage_windows

        controller, alert = await _admission(env, monkeypatch)
        try:
            sid = (await env.enabled(overlap="queue"))["schedule_id"]
            await env.due(sid)
            await env.scheduler.tick()
            [first] = env.bus.of("task_start")
            await env.due(sid)
            await env.scheduler.tick()
            assert sorted(run["status"] for run in await env.runs(sid)) == ["queued", "running"]

            resets = env.clock.now + timedelta(hours=2)
            await _window(env, utilization=0.95, resets_at=resets)
            await env.end_task(first, "completed")
            await env.scheduler.tick()
            await _settle()
            # The stand-in bus starts nothing, so the scheduler may publish the first task's start again.
            assert set(env.bus.of("task_start")) == {first}
            assert sorted(run["status"] for run in await env.runs(sid)) == ["completed", "queued"]
            assert (await _hold(env, sid))["reason"] == "high_utilization"

            env.clock.now = resets + timedelta(seconds=1)
            await env.scheduler.tick()
            await _settle()
            assert len(set(env.bus.of("task_start"))) == 2
            assert "running" in {run["status"] for run in await env.runs(sid)}
        finally:
            await controller.stop()
            usage_windows.clear_cache()

    run_scheduled(test, monkeypatch, tmp_path)


def test_an_operator_run_now_is_not_held(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        from looper.agents import usage_windows

        controller, alert = await _admission(env, monkeypatch)
        try:
            sid = (await env.enabled())["schedule_id"]
            await _window(env, utilization=0.95, resets_at=env.clock.now + timedelta(hours=2))
            run_id = await env.scheduler.run_now(sid, operator=True)
            assert run_id is not None
            [run] = await env.runs(sid)
            assert run["trigger"] == "manual" and len(env.bus.of("task_start")) == 1
        finally:
            await controller.stop()
            usage_windows.clear_cache()

    run_scheduled(test, monkeypatch, tmp_path)


async def _lift(env: ScheduleEnv, controller, *, name: str = "seven_day") -> None:
    from looper.db import provider_limits

    await provider_limits.upsert(BUILTIN, name, {
        "status": "allowed", "utilization": 0.10, "source": "claude_stream", "observed_at": env.clock.now},
        pool=env.pool)
    await controller.wake()
    await _settle()


def test_occurrences_held_by_a_pause_fire_once_after_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No burst: every occurrence the pause covered becomes one firing of the latest, as scheduled."""
    async def test(env: ScheduleEnv) -> None:
        from looper.agents import usage_windows

        controller, alert = await _admission(env, monkeypatch)
        try:
            sid = (await env.enabled())["schedule_id"]  # every 5 minutes
            await env.due(sid)
            resets = env.clock.now + timedelta(minutes=30)
            await _window(env, utilization=0.95, resets_at=resets)
            for _ in range(6):  # every occurrence for 30 minutes comes due while held
                await env.scheduler.tick()
                await _settle()
                env.clock.now += timedelta(minutes=5)
            assert await env.runs(sid) == [] and env.bus.of("task_start") == []

            env.clock.now = resets + timedelta(seconds=1)
            for _ in range(3):
                await env.scheduler.tick()
                await _settle()
            [run] = await env.runs(sid)
            latest = resets.replace(second=0, microsecond=0) - timedelta(minutes=resets.minute % 5)
            assert run["trigger"] == "scheduled" and run["missed"] == 0
            assert datetime.fromisoformat(run["scheduled_for"]) == latest
            assert len(set(env.bus.of("task_start"))) == 1
            assert await env.pool.fetchval("SELECT count(*) FROM tasks") == 1
            alert.assert_awaited()
            assert alert.await_args_list[0].kwargs["deferred"] == 1  # one schedule, however many occurrences
        finally:
            await controller.stop()
            usage_windows.clear_cache()

    run_scheduled(test, monkeypatch, tmp_path)


@pytest.mark.parametrize("catch_up,restarted,expected", [
    ("skip", False, ("running", "scheduled")),
    ("once", False, ("running", "scheduled")),
    ("skip", True, ("skipped_missed", "scheduled")),
    ("once", True, ("running", "catch_up")),
], ids=["skip", "once", "skip-after-restart", "once-after-restart"])
def test_an_occurrence_that_expires_while_held(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                               catch_up: str, restarted: bool, expected: tuple[str, str]) -> None:
    """The latest occurrence is more than the 2-minute grace old when the pause ends. The hold's note makes it fire
    as scheduled whatever the catch-up rule; a restart drops the note, and the schedule's catch-up rule decides."""
    async def test(env: ScheduleEnv) -> None:
        from looper.agents import usage_windows

        controller, alert = await _admission(env, monkeypatch)
        try:
            sid = (await env.enabled(catch_up=catch_up))["schedule_id"]
            await env.due(sid)
            occurrence = env.clock.now - timedelta(seconds=10)
            resets = occurrence + timedelta(minutes=3)  # the occurrence is 3 min old when the pause ends
            await _window(env, utilization=0.95, resets_at=resets)
            await env.scheduler.tick()
            await _settle()
            assert await env.runs(sid) == [] and (await _hold(env, sid))["reason"] == "high_utilization"

            if restarted:
                usage_windows.clear_cache()  # what a restart keeps of a held firing: nothing in memory
            env.clock.now = resets + timedelta(seconds=1)
            await env.scheduler.tick()
            await _settle()
            [run] = await env.runs(sid)
            assert (run["status"], run["trigger"]) == expected
            assert datetime.fromisoformat(run["scheduled_for"]) == occurrence
            assert len(env.bus.of("task_start")) == (0 if expected[0] == "skipped_missed" else 1)
        finally:
            await controller.stop()
            usage_windows.clear_cache()

    run_scheduled(test, monkeypatch, tmp_path)


@pytest.mark.parametrize("reset_known", [True, False], ids=["known-reset", "unknown-reset"])
def test_a_run_held_by_the_pause_keeps_its_timeout_clock_still(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                               reset_known: bool) -> None:
    """A run started below the threshold; a later turn of its task waits on the paused lane. While it waits the run's
    timeout clock stands still, and the task detail carries the typed hold. With an unknown reset the clock runs."""
    async def test(env: ScheduleEnv) -> None:
        from looper.agents import usage_windows
        from looper.agents.lanes import Lane

        controller, alert = await _admission(env, monkeypatch)
        waiter = None
        try:
            sid = (await env.enabled(run_timeout_seconds=600))["schedule_id"]
            await env.due(sid)
            await env.scheduler.tick()
            [task_id] = env.bus.of("task_start")
            [first] = await env.runs(sid)
            fired = env.clock.now

            async def status() -> str:  # later firings of the schedule may add runs beside this one
                return next(r for r in await env.runs(sid) if r["run_id"] == first["run_id"])["status"]

            await _window(env, utilization=0.95, resets_at=fired + timedelta(hours=3) if reset_known else None)
            waiter = asyncio.create_task(controller.acquire(BUILTIN, Lane.BACKGROUND, f"planner-{task_id}",
                                                            task_id=task_id))
            await _settle()
            assert not waiter.done()
            detail = await env.ok("POST", "/api/v1/tasks/detail", {"task_id": task_id})
            assert detail["usage_hold"]["reason"] == "high_utilization"
            assert detail["usage_hold"]["reset_known"] is reset_known and detail["usage_hold"]["window"] == "seven_day"
            assert detail["usage_hold"]["utilization"] == 0.95

            env.clock.now = fired + timedelta(minutes=5)
            await env.scheduler.tick()
            env.clock.now = fired + timedelta(minutes=20)  # past the 10-minute timeout, 15 of them held
            await env.scheduler.tick()
            if not reset_known:
                assert await status() == "timed_out"
                return
            assert await status() == "running"

            await _lift(env, controller)
            await waiter
            await controller.release(f"planner-{task_id}")
            assert "usage_hold" not in await env.ok("POST", "/api/v1/tasks/detail", {"task_id": task_id})
            env.clock.now = fired + timedelta(minutes=22)
            await env.scheduler.tick()
            assert await status() == "running"
            env.clock.now = fired + timedelta(minutes=27, seconds=1)  # 10 min of the clock: 5 before, 5 after
            await env.scheduler.tick()
            assert await status() == "timed_out"
        finally:
            if waiter is not None and not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            await controller.stop()
            usage_windows.clear_cache()

    run_scheduled(test, monkeypatch, tmp_path)
