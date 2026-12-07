"""Host admission on the real worker/drain wiring: waiting then running, stop while waiting, drain exclusion,
the background typed expiry versus the user-task attention path, and the guarantee that Manager and Planner turns
are never gated."""
from __future__ import annotations

import asyncio
import inspect
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import host_admission as ha
from looper.agents.agent_settings import AgentType
from looper.agents.host_admission import Mode, Signals
from looper.agents.lanes import Lane
from looper.agents.tiers import worker
from tests.db_support import DSN, run_db, until

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


def _overloaded() -> Signals:
    return Signals(load_per_cpu=5.0, available_memory_ratio=0.01, fenced=False)


def _healthy() -> Signals:
    return Signals(load_per_cpu=0.1, available_memory_ratio=0.5, fenced=False)


@pytest.fixture(autouse=True)
def _gate_off_after():
    ha.reset_for_tests(Mode.OFF)
    yield
    ha.reset_for_tests(Mode.OFF)


async def _worker_pool(monkeypatch, *, drain=None):
    root = tempfile.TemporaryDirectory()
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=Path(root.name), drain=drain)
    monkeypatch.setattr(pool, "_activity", AsyncMock())
    return pool, root


def test_worker_waits_then_runs(monkeypatch):
    async def test(pool):
        state = {"signals": _overloaded()}

        async def reader():
            return state["signals"]

        ha.reset_for_tests(Mode.ENFORCE, ncpu=8, check_interval=0.02, signal_reader=reader)
        wp, root = await _worker_pool(monkeypatch)
        ctx = SimpleNamespace(worker_id="w-wait", parent_task_id="task-wait")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def use_slot():
            async with wp._host_slot(ctx, Lane.USER_TASK):
                entered.set()
                await release.wait()

        slot_task = asyncio.create_task(use_slot())
        await until(lambda: ha.waiting("w-wait"), "the worker registers as a host waiter")
        assert "w-wait" in wp._admission_waiting
        assert not entered.is_set()

        state["signals"] = _healthy()
        await until(entered.is_set, "the worker runs once the host recovers")
        assert not ha.waiting("w-wait")
        release.set()
        await slot_task
        assert wp._admission_waiting == set()
        root.cleanup()

    run_db(test, monkeypatch)


def test_stop_while_waiting(monkeypatch):
    async def test(pool):
        async def reader():
            return _overloaded()

        ha.reset_for_tests(Mode.ENFORCE, ncpu=8, check_interval=0.02, signal_reader=reader)
        wp, root = await _worker_pool(monkeypatch)
        ctx = SimpleNamespace(worker_id="w-stop", parent_task_id="task-stop")

        async def use_slot():
            async with wp._host_slot(ctx, Lane.BACKGROUND):
                raise AssertionError("the stopped run must never start")

        slot_task = asyncio.create_task(use_slot())
        await until(lambda: ha.waiting("w-stop"), "the worker is waiting")
        slot_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await slot_task

        # A stop leaves nothing behind: no waiter, no attention item, no drain marker.
        assert not ha.waiting("w-stop")
        assert ha.snapshot()["waiting"] == {"interactive": 0, "user_task": 0, "recovery": 0, "background": 0}
        assert ha.attention_items() == []
        assert wp._admission_waiting == set()
        root.cleanup()

    run_db(test, monkeypatch)


def test_drain_not_blocked_by_waiters(monkeypatch):
    async def test(pool):
        from looper.agents.drain import DrainScope, DrainState

        state = {"signals": _overloaded()}

        async def reader():
            return state["signals"]

        ha.reset_for_tests(Mode.ENFORCE, ncpu=8, check_interval=0.02, signal_reader=reader)
        drain = DrainState()
        wp, root = await _worker_pool(monkeypatch, drain=drain)
        ctx = SimpleNamespace(worker_id="w-drain", parent_task_id="task-drain")
        entered = asyncio.Event()

        async def use_slot():
            async with wp._host_slot(ctx, Lane.USER_TASK):
                entered.set()
                await asyncio.Event().wait()

        slot_task = asyncio.create_task(use_slot())
        await until(lambda: ha.waiting("w-drain"), "the worker is waiting")

        # The waiting run holds a task slot but must not hold the service drain.
        process = worker.WorkerProcess(worker_id="w-drain", task_id="step-drain", plan_id="p",
                                       parent_task_id="task-drain")
        wp._active["w-drain"] = process
        wp._slots["w-drain"] = (AgentType.WORKER, "task-drain")
        assert wp.drain_waiting()["runs"] == []

        drain.begin(DrainScope.TURNS)
        state["signals"] = _healthy()
        # While draining, even a recovered host does not start the heavy run.
        await asyncio.sleep(0.1)
        assert not entered.is_set()

        slot_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await slot_task
        root.cleanup()

    run_db(test, monkeypatch)


def test_background_expires_typed_user_never(monkeypatch):
    async def test(pool):
        async def reader():
            return _overloaded()

        # Background work gives up after the bounded wait with the typed reason.
        ha.reset_for_tests(Mode.ENFORCE, ncpu=8, check_interval=0.02, background_max_wait=0.08,
                           signal_reader=reader)
        wp, root = await _worker_pool(monkeypatch)
        bg_ctx = SimpleNamespace(worker_id="w-bg", parent_task_id="task-bg")
        with pytest.raises(worker._HostWaitExpired) as exc_info:
            async with wp._host_slot(bg_ctx, Lane.BACKGROUND):
                raise AssertionError("an expired background run must never start")
        assert exc_info.value.reason == "load"
        assert ha.snapshot()["expired"] == 1
        assert not ha.waiting("w-bg")
        root.cleanup()

        # A user task is never failed: after the attention window it asks for the operator and keeps waiting.
        ha.reset_for_tests(Mode.ENFORCE, ncpu=8, check_interval=0.02, user_attention_after=0.08,
                           signal_reader=reader)
        user_pool, user_root = await _worker_pool(monkeypatch)
        user_ctx = SimpleNamespace(worker_id="w-user", parent_task_id="task-user")
        entered = asyncio.Event()

        async def use_slot():
            async with user_pool._host_slot(user_ctx, Lane.USER_TASK):
                entered.set()

        slot_task = asyncio.create_task(use_slot())
        await until(lambda: len(ha.attention_items()) == 1, "the user run asks for the operator")
        item = ha.attention_items()[0]
        assert item["owner"] == "w-user" and item["reason"] == "load" and item["task_id"] == "task-user"
        assert not entered.is_set() and not slot_task.done()
        await until(lambda: any("host_admission.release" in c.args[3]
                                for c in user_pool._activity.await_args_list),
                    "the attention activity names the operator release")

        # The operator override admits it even though the host is still overloaded; nothing expired.
        assert await ha.release("w-user") is True
        await asyncio.wait_for(slot_task, 2.0)
        assert entered.is_set()
        assert ha.snapshot()["expired"] == 0
        user_root.cleanup()

    run_db(test, monkeypatch)


def test_manager_and_planner_never_gated(monkeypatch):
    async def test(pool):
        from looper.agents import acceptance_runner, wait_service
        from looper.agents.tiers import manager, planner, task_manager

        # The decision-making turns must never import or call the heavy-work gate.
        for module in (manager, planner, task_manager):
            assert "host_admission" not in inspect.getsource(module), module.__name__

        # Positive control: the three heavy entry points the gate is allowed to wrap do reference it.
        for module in (worker, acceptance_runner, wait_service):
            assert "host_admission" in inspect.getsource(module), module.__name__

        # An overloaded, enforcing gate still lets ordinary (non-gated) coroutines run immediately.
        async def reader():
            return _overloaded()

        ha.reset_for_tests(Mode.ENFORCE, ncpu=8, check_interval=0.02, signal_reader=reader)
        done = asyncio.Event()

        async def plain_decision_turn():
            await asyncio.sleep(0)
            done.set()

        await asyncio.wait_for(plain_decision_turn(), 1.0)
        assert done.is_set()

    run_db(test, monkeypatch)
