"""Default off: with the switch absent or off no host signal is read, nothing is queued or written, and the worker
path is byte-identical to a server without the gate."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import host_admission
from looper.agents.host_admission import Mode
from looper.agents.lanes import Lane
from looper.agents.tiers import worker


def test_off_reads_no_signal_writes_nothing(monkeypatch, tmp_path):
    async def forbidden_reader():
        raise AssertionError("off mode must not read host signals")

    async def run():
        host_admission.reset_for_tests(Mode.OFF, signal_reader=forbidden_reader)
        assert host_admission.enabled() is False
        entered = asyncio.Event()
        async with host_admission.slot("off-one", Lane.USER_TASK):
            entered.set()
        assert entered.is_set()
        snapshot = host_admission.snapshot()
        assert snapshot == {
            "mode": "off", "ncpu": snapshot["ncpu"], "running": 0,
            "waiting": {"interactive": 0, "user_task": 0, "recovery": 0, "background": 0},
            "would_hold": {}, "expired": 0, "attention": 0, "thresholds": snapshot["thresholds"]}
        assert host_admission.waiting("off-one") is False
        assert host_admission.attention_items() == []

        # The worker's host-slot wrapper short-circuits before registering any waiter when the gate is off.
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path)
        monkeypatch.setattr(pool, "_activity", AsyncMock())
        ctx = SimpleNamespace(worker_id="w-off", parent_task_id="task-off")
        async with pool._host_slot(ctx, Lane.USER_TASK):
            assert pool._admission_waiting == set()
        assert pool._admission_waiting == set()
        pool._activity.assert_not_awaited()

        # initialize() with no stored setting leaves the gate off and still reads no signal.
        from looper.db import system_settings

        monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={}))
        await host_admission.initialize()
        assert host_admission.mode() is Mode.OFF

    asyncio.run(run())


def test_an_unknown_stored_mode_fails_back_to_off(monkeypatch):
    async def run():
        from looper.db import system_settings

        monkeypatch.setattr(system_settings, "get_settings",
                            AsyncMock(return_value={host_admission.SETTING_KEY: "banana"}))
        await host_admission.initialize()
        assert host_admission.mode() is Mode.OFF

    asyncio.run(run())


def test_the_switch_persists_only_its_own_setting_and_round_trips(monkeypatch):
    from looper.agents import host_admission_settings

    stored, writes = {}, []

    async def read(keys):
        return {key: stored[key] for key in keys if key in stored}

    async def write(values):
        writes.append(values)
        for key, value in values.items():
            if value is None:
                stored.pop(key, None)
            else:
                stored[key] = value

    async def run():
        from looper.db import system_settings

        monkeypatch.setattr(system_settings, "get_settings", read)
        monkeypatch.setattr(system_settings, "put_settings", write)

        view = await host_admission_settings.update("observe")
        assert view["mode"] == "observe" and host_admission.mode() is Mode.OBSERVE
        assert stored == {host_admission.SETTING_KEY: "observe"}

        view = await host_admission_settings.update(None)  # null restores default off
        assert view["mode"] == "off" and host_admission.mode() is Mode.OFF
        assert stored == {}

        with pytest.raises(ValueError, match="mode must be one of"):
            await host_admission_settings.update("banana")
        # Only the host admission key is ever written.
        assert all(list(row) == [host_admission.SETTING_KEY] for row in writes)

    asyncio.run(run())


def test_worker_start_enters_both_slots_with_the_gate_off(monkeypatch, tmp_path):
    """The run loop enters `_host_slot` and then `_account_slot`; both must be async context managers. Nothing on
    this path is replaced: the real `_account_slot` runs against the real account admission (inactive by default)."""
    async def run():
        host_admission.reset_for_tests(Mode.OFF)
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path)
        monkeypatch.setattr(pool, "_activity", AsyncMock())
        ctx = SimpleNamespace(
            worker_id="w-start", parent_task_id="",
            launch=SimpleNamespace(profile=SimpleNamespace(provider=SimpleNamespace(id="provider-a"))))
        entered = False
        async with pool._host_slot(ctx, Lane.USER_TASK):
            async with pool._account_slot(ctx, Lane.USER_TASK):
                entered = True
        assert entered

    asyncio.run(run())
