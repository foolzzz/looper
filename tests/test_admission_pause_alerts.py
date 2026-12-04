"""A paused background lane is never silent: one alert as it pauses, one as it resumes, a typed schedule hold.

Synthetic accounts and windows only; storage and channels are stand-ins.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from looper.agents import admission, admission_notices
from looper.agents.lanes import Lane
from looper.agents.usage_windows import COOLDOWN, Hold, HoldReason

NOW = datetime(2026, 11, 23, tzinfo=timezone.utc)
RESET = NOW + timedelta(days=2)


def _window(utilization=0.95, resets_at=RESET, name="seven_day"):
    return {"window_name": name, "status": "warning", "utilization": utilization, "resets_at": resets_at,
            "observed_at": NOW - timedelta(minutes=1)}


@pytest.fixture
def controller(monkeypatch):
    from looper.db import profile_registry, provider_admission, provider_limits

    monkeypatch.setattr(profile_registry, "get_provider", AsyncMock(return_value={
        "id": "account", "name": "Account", "max_concurrency": None, "vendor_type": "anthropic"}))
    monkeypatch.setattr(provider_limits, "windows", AsyncMock(return_value=[_window()]))
    monkeypatch.setattr(provider_admission, "read_all", AsyncMock(return_value=[]))
    monkeypatch.setattr(provider_admission, "save", AsyncMock(return_value=1))
    monkeypatch.setattr(admission, "_freeze_alert", AsyncMock())
    alert = AsyncMock()
    monkeypatch.setattr(admission, "_pause_alert", alert)
    c = admission.Controller(now=lambda: NOW)
    c.active = True
    monkeypatch.setattr(admission, "_controller", c)
    return c, alert, provider_limits.windows


async def _settle():
    for _ in range(8):
        await asyncio.sleep(0)


def test_one_alert_as_the_lane_pauses_and_one_as_it_resumes(controller):
    c, alert, windows = controller
    heard: list[str] = []

    async def on_wait(message):
        heard.append(message)

    async def scenario():
        held = asyncio.create_task(c.acquire("account", Lane.BACKGROUND, "scheduled-planner", on_wait=on_wait))
        await _settle()
        for _ in range(3):
            await c.wake()
            await _settle()
        assert not held.done()
        alert.assert_awaited_once()
        assert alert.await_args.args == ("account",)
        assert alert.await_args.kwargs == {"paused": True, "window": "seven_day", "utilization": 0.95,
                                           "resets_at": RESET, "started": NOW, "deferred": 0, "waiting": 1}
        assert "background work is paused" in heard[-1] and "seven_day" in heard[-1] and "95%" in heard[-1]
        assert not any(m.startswith("Waits for") for m in heard)

        windows.return_value = [_window(utilization=0.10)]
        await c.wake()
        await held
        await c.release("scheduled-planner")
        await _settle()
        assert alert.await_count == 2
        assert alert.await_args.kwargs["paused"] is False
        assert alert.await_args.kwargs["window"] == "seven_day"
        await c.stop()

    asyncio.run(scenario())


def test_below_the_threshold_nothing_pauses_or_alerts(controller):
    c, alert, windows = controller
    windows.return_value = [_window(utilization=0.94)]
    heard: list[str] = []

    async def on_wait(message):
        heard.append(message)

    async def scenario():
        async with c.slot("account", Lane.BACKGROUND, owner="background", on_wait=on_wait):
            pass
        assert await c.schedule_hold("account", "schedule-a") is None
        await c.recheck_pauses()
        await _settle()
        alert.assert_not_awaited()
        assert c.pauses == {}

    asyncio.run(scenario())


def test_a_user_task_waiter_keeps_the_slot_message(controller):
    c, alert, windows = controller
    from looper.db import profile_registry

    profile_registry.get_provider.return_value["max_concurrency"] = 1
    heard: list[str] = []

    async def on_wait(message):
        heard.append(message)

    async def scenario():
        async with c.slot("account", Lane.USER_TASK, owner="first"):
            waiter = asyncio.create_task(c.acquire("account", Lane.USER_TASK, "second", on_wait=on_wait))
            await _settle()
            assert heard == ["Waits for Account's slot (1 running, limit 1)"]
        await waiter
        await c.release("second")
        await c.stop()

    asyncio.run(scenario())


def test_a_paused_firing_gets_a_typed_hold_and_is_counted(controller):
    c, alert, windows = controller

    async def scenario():
        hold = await c.schedule_hold("account", "schedule-a")
        assert hold == Hold(RESET, HoldReason.HIGH_UTILIZATION, True, "seven_day")
        assert await c.schedule_hold("account", "schedule-b") == hold
        assert await c.schedule_hold("account", "schedule-a") == hold
        assert c.pauses["account"].deferred == {"schedule-a", "schedule-b"}
        alert.assert_not_awaited()  # sent once the scheduler pass is over

        await c.recheck_pauses()
        await _settle()
        alert.assert_awaited_once()
        assert alert.await_args.kwargs["paused"] is True and alert.await_args.kwargs["deferred"] == 2

        await c.recheck_pauses()
        await _settle()
        alert.assert_awaited_once()

        windows.return_value = [_window(utilization=0.2)]
        assert await c.schedule_hold("account", "schedule-a") is None
        await c.recheck_pauses()
        await _settle()
        assert alert.await_count == 2
        assert alert.await_args.kwargs["paused"] is False and alert.await_args.kwargs["deferred"] == 2
        await c.stop()

    asyncio.run(scenario())


def test_the_resume_alert_needs_no_waiter_or_firing(controller):
    c, alert, windows = controller

    async def scenario():
        await c.schedule_hold("account", "schedule-a")
        windows.return_value = []
        await c.recheck_pauses()
        await _settle()
        assert [call.kwargs["paused"] for call in alert.await_args_list] == [True, False]
        await c.stop()

    asyncio.run(scenario())


def test_an_unknown_reset_holds_for_a_cooldown(controller):
    c, alert, windows = controller
    windows.return_value = [_window(resets_at=None)]

    async def scenario():
        assert await c.schedule_hold("account", "schedule-a") == Hold(
            NOW + COOLDOWN, HoldReason.HIGH_UTILIZATION, False, "seven_day")

    asyncio.run(scenario())


@pytest.mark.parametrize("reset,expected", [
    (RESET, Hold(RESET, HoldReason.QUOTA_FAILURE, True, None)),
    (None, Hold(NOW + timedelta(minutes=5), HoldReason.QUOTA_COOLDOWN, False, None)),
])
def test_a_frozen_account_holds_a_firing_until_its_reset(controller, reset, expected):
    c, alert, windows = controller
    windows.return_value = []

    async def scenario():
        await c.transition("account", admission.QuotaFailure(reset, None))
        assert await c.schedule_hold("account", "schedule-a") == expected
        assert c.pauses == {}
        await c.stop()

    asyncio.run(scenario())


def test_a_probing_account_does_not_hold_a_firing(controller):
    c, alert, windows = controller
    windows.return_value = []

    async def scenario():
        await c.transition("account", admission.QuotaFailure(None, None))
        c.now = lambda: NOW + timedelta(minutes=6)
        assert await c.schedule_hold("account", "schedule-a") is None
        await c.stop()

    asyncio.run(scenario())


def test_admission_off_holds_nothing(controller):
    c, alert, windows = controller
    c.active = False

    async def scenario():
        assert await admission.schedule_hold("account", "schedule-a") is None
        await admission.recheck_pauses()
        windows.assert_not_awaited()
        alert.assert_not_awaited()

    asyncio.run(scenario())


def test_pause_and_resume_texts_and_keys(monkeypatch):
    from looper.db import profile_registry

    monkeypatch.setattr(profile_registry, "get_provider", AsyncMock(return_value={"name": "Synthetic account"}))
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(admission_notices, "operator_notice", sent)
    common = {"window": "seven_day", "utilization": 0.95, "resets_at": RESET, "started": NOW, "deferred": 3,
              "waiting": 1}

    async def scenario():
        assert await admission_notices.pause_alert("account", paused=True, **common)
        assert await admission_notices.pause_alert("account", paused=False, **common)
        await admission_notices.pause_alert("account", paused=True, **{**common, "resets_at": None})

    asyncio.run(scenario())
    (pause_key, pause_text), (resume_key, resume_text), (open_key, open_text) = [
        call.args for call in sent.await_args_list]
    reset = RESET.astimezone().strftime("%Y-%m-%d %H:%M %Z")
    assert pause_key == f"admission_pause:account:seven_day:{RESET.isoformat()}"
    assert resume_key == f"admission_resume:account:seven_day:{RESET.isoformat()}"
    assert open_key == f"admission_pause:account:seven_day:day-{NOW.astimezone().date().isoformat()}"
    assert all(part in pause_text for part in ("Synthetic account", "seven_day", "95%", reset, "3 个定时运行延后",
                                               "1 个后台运行等待"))
    assert "已恢复" in resume_text and "3 个定时运行延后" in resume_text
    assert "重置时间未知" in open_text
