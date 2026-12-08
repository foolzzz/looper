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


def test_a_paused_waiter_carries_a_typed_hold_beside_its_text(controller):
    c, alert, windows = controller
    heard: list[str] = []

    async def on_wait(message):
        heard.append(message)

    async def scenario():
        held = asyncio.create_task(c.acquire("account", Lane.BACKGROUND, "scheduled-planner", on_wait=on_wait,
                                             task_id="task-1"))
        await _settle()
        assert not held.done() and "background work is paused" in heard[-1]
        assert admission.task_hold("task-1") == admission.WaitHold("high_utilization", "seven_day", 0.95, RESET, True)
        assert admission.wait_metadata("scheduled-planner") == {"usage_hold": {
            "reason": "high_utilization", "until": RESET.isoformat(), "reset_known": True, "window": "seven_day",
            "utilization": 0.95}}
        assert admission.task_hold("task-2") is None and admission.wait_metadata("another-owner") is None

        windows.return_value = [_window(utilization=0.10)]
        await c.wake()
        await held
        assert admission.task_hold("task-1") is None and admission.wait_metadata("scheduled-planner") is None
        await c.release("scheduled-planner")
        await c.stop()

    asyncio.run(scenario())


def test_a_paused_waiter_with_an_unknown_reset_says_so(controller):
    c, alert, windows = controller
    windows.return_value = [_window(resets_at=None)]

    async def scenario():
        held = asyncio.create_task(c.acquire("account", Lane.BACKGROUND, "processor", task_id="task-1",
                                             on_wait=AsyncMock()))
        await _settle()
        assert admission.wait_metadata("processor") == {"usage_hold": {
            "reason": "high_utilization", "until": None, "reset_known": False, "window": "seven_day",
            "utilization": 0.95}}
        held.cancel()
        await asyncio.gather(held, return_exceptions=True)
        await c.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("reset", [RESET, None], ids=["known", "unknown"])
def test_a_frozen_waiter_carries_a_typed_hold(controller, reset):
    c, alert, windows = controller
    windows.return_value = []

    async def scenario():
        await c.transition("account", admission.QuotaFailure(reset, None))
        held = asyncio.create_task(c.acquire("account", Lane.USER_TASK, "worker-1", task_id="task-1",
                                             on_wait=AsyncMock()))
        await _settle()
        hold = admission.task_hold("task-1")
        if reset is not None:
            assert hold == admission.WaitHold("quota_failure", None, None, RESET, True)
        else:
            assert hold == admission.WaitHold("quota_cooldown", None, None, c.states["account"].until, False)
            assert hold.until is not None and hold.until > NOW
        held.cancel()
        await asyncio.gather(held, return_exceptions=True)
        await c.stop()

    asyncio.run(scenario())


def test_a_slot_waiter_has_no_typed_hold(controller):
    c, alert, windows = controller
    from looper.db import profile_registry

    profile_registry.get_provider.return_value["max_concurrency"] = 1
    windows.return_value = []

    async def scenario():
        async with c.slot("account", Lane.BACKGROUND, owner="first"):
            waiter = asyncio.create_task(c.acquire("account", Lane.BACKGROUND, "second", task_id="task-1",
                                                   on_wait=AsyncMock()))
            await _settle()
            assert not waiter.done()
            assert admission.task_hold("task-1") is None and admission.wait_metadata("second") is None
        await waiter
        await c.release("second")
        await c.stop()

    asyncio.run(scenario())


def test_a_frozen_hold_never_shows_a_time_in_the_past(controller):
    """Admission keeps a freeze 60 s past the reset; in that minute the hold shows the freeze's end."""
    c, alert, windows = controller
    windows.return_value = []

    async def scenario():
        await c.transition("account", admission.QuotaFailure(RESET, None))
        assert (await c.schedule_hold("account", "schedule-a")).until == RESET
        c.now = lambda: RESET + timedelta(seconds=30)
        hold = await c.schedule_hold("account", "schedule-a")
        assert hold.reason is HoldReason.QUOTA_FAILURE and hold.until == RESET + timedelta(seconds=60)
        held = asyncio.create_task(c.acquire("account", Lane.BACKGROUND, "worker-1", task_id="task-1",
                                             on_wait=AsyncMock()))
        await _settle()
        assert admission.task_hold("task-1").until == RESET + timedelta(seconds=60)
        held.cancel()
        await asyncio.gather(held, return_exceptions=True)
        await c.stop()

    asyncio.run(scenario())


def test_schedule_hold_reads_the_windows_outside_the_admission_lock(controller):
    c, alert, windows = controller
    seen: list[bool] = []

    async def read(provider_id):
        seen.append(c.lock.locked())
        return [_window()]

    windows.side_effect = read

    async def scenario():
        assert (await c.schedule_hold("account", "schedule-a")).reason is HoldReason.HIGH_UTILIZATION
        assert seen == [False]
        await c.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("reset", [RESET, None], ids=["known", "unknown"])
def test_a_restart_within_the_same_pause_sends_no_second_alert(monkeypatch, reset):
    """The claim rows outlive a restart; a new controller that finds the same pause makes the same keys."""
    import hashlib
    import re

    from looper.agents import gate_service
    from looper.agents.admission_notices import NoticeReceipt, operator_notice_receipt
    from looper.agents.channels.base import PostReceipt
    from looper.agents.gate_service import GateChat
    from looper.agents.task_notice import NotifyChannel, NotifyTarget, TargetKind
    from looper.db import channel_outbox, profile_registry, provider_admission, provider_limits, system_settings

    rows: dict[str, str] = {}
    written_at: dict[str, datetime] = {}
    clock = {"at": NOW}
    sent_keys: set[tuple[str, str, str]] = set()
    chat = GateChat(
        NotifyChannel.TELEGRAM,
        NotifyTarget(TargetKind.CHAT, "operator-chat"),
        "channel-telegram",
    )

    def like(value: str, pattern: str) -> bool:
        """SQL ``LIKE``: ``%`` is any text and ``_`` is one character."""
        parts = []
        for char in pattern:
            if char == "%":
                parts.append(".*")
            elif char == "_":
                parts.append(".")
            else:
                parts.append(re.escape(char))
        return re.fullmatch("".join(parts), value) is not None

    async def get_settings(keys, *, pool=None):
        return {key: rows[key] for key in keys if key in rows}

    async def claim_lease(key, owner, *, expired_pattern, seconds):
        """Claim a free key, refuse a live lease, and take over an expired one for the same operation."""
        current = rows.get(key)
        if current is None:
            rows[key] = owner
            written_at[key] = clock["at"]
            return True
        age = (clock["at"] - written_at[key]).total_seconds()
        if like(current, expired_pattern) and age >= seconds:
            rows[key] = owner
            written_at[key] = clock["at"]
            return True
        return False

    async def finish_lease(key, owner, *, receipt):
        """Only the current owner records ``sent`` or releases the lease."""
        if rows.get(key) != owner:
            return False
        if receipt is None:
            del rows[key]
            written_at.pop(key, None)
            return True
        rows[key] = receipt
        written_at[key] = clock["at"]
        return True

    sends: list[tuple[str, str]] = []

    async def sender(channel, chat_id, text, *, group=None, idempotency_key=None):
        sends.append((idempotency_key, text))
        return True, None

    async def has_sent_key(channel_id, chat_id, idempotency_key):
        return (channel_id, chat_id, idempotency_key) in sent_keys

    async def receipt_sender(channel_id, target, text, *, idempotency_key=None):
        sends.append((idempotency_key, text))
        return PostReceipt(True)

    # Pause alerts dedupe through the lease, which reads the target kind before it sends.
    monkeypatch.setattr(system_settings, "get_settings", get_settings)
    monkeypatch.setattr(system_settings, "claim_lease", claim_lease)
    monkeypatch.setattr(system_settings, "finish_lease", finish_lease)
    monkeypatch.setattr(system_settings, "put_settings", AsyncMock())
    monkeypatch.setattr(channel_outbox, "has_sent_key", has_sent_key)
    monkeypatch.setattr(gate_service, "dashboard_target", AsyncMock(return_value=chat))
    monkeypatch.setattr(admission_notices, "_sender", sender)
    monkeypatch.setattr(profile_registry, "get_provider", AsyncMock(return_value={
        "id": "account", "name": "Account", "max_concurrency": None, "vendor_type": "anthropic"}))
    monkeypatch.setattr(provider_limits, "windows", AsyncMock(return_value=[_window(resets_at=reset)]))
    monkeypatch.setattr(provider_admission, "read_all", AsyncMock(return_value=[]))

    async def one_life(now):
        clock["at"] = now
        c = admission.Controller(now=lambda: now)
        c.active = True
        monkeypatch.setattr(admission, "_controller", c)
        assert (await c.schedule_hold("account", "schedule-a")).reason is HoldReason.HIGH_UTILIZATION
        await c.recheck_pauses()
        for _ in range(50):
            await asyncio.sleep(0)
        await c.stop()

    async def scenario():
        await one_life(NOW)
        assert len(sends) == 1 and "后台车道暂停" in sends[0][1]
        await one_life(NOW + timedelta(minutes=10))  # a restart later in the same pause
        assert len(sends) == 1
        key = next(iter(rows))
        assert rows[key] == "sent"
        # The clock above is already past the lease. A crashed receipt write leaves an expired lease whose
        # outbox row is sent: recovery records sent and does not send again.
        route = f"{chat.channel_id}/{chat.target.kind.value}/{chat.target.id}"
        binding = hashlib.sha256(route.encode()).hexdigest()
        rows[key] = f"sending:expired:{binding}"
        idempotency_key = "notice:" + hashlib.sha256(key.encode()).hexdigest()[:40]
        sent_keys.add((chat.channel_id, chat.target.id, idempotency_key))
        monkeypatch.setattr(admission_notices, "_receipt_sender", receipt_sender)
        assert await operator_notice_receipt(key, "again") is NoticeReceipt.PREVIOUSLY_CONFIRMED
        assert len(sends) == 1
        assert rows[key] == "sent"

    asyncio.run(scenario())


def test_a_held_planner_turn_writes_the_typed_hold_beside_its_status_text(controller, monkeypatch):
    from types import SimpleNamespace as NS

    from looper.agents import turn_admission
    from looper.agents.tiers.planner_protocol import TurnKind

    c, alert, windows = controller
    monkeypatch.setattr(admission, "slot", c.slot)
    monkeypatch.setattr(admission, "worker_lane", AsyncMock(return_value=Lane.BACKGROUND))
    planner = NS(agent_id="planner-task-1", _task_id="task-1", _turn_kind=TurnKind.DECISION,
                 _admission_recovered=False, _activity=AsyncMock())

    @turn_admission.admitted_planner_exchange
    async def exchange(agent, text, process, limit, **kwargs):
        return "answer"

    async def scenario():
        turn = asyncio.create_task(exchange(planner, "[DECISION]", NS(launch=NS(profile=NS(provider=NS(
            id="account")))), 10))
        await _settle()
        assert not turn.done() and admission.task_hold("task-1") is not None
        kind, text = planner._activity.await_args.args
        assert kind == "phase" and "background work is paused" in text
        assert planner._activity.await_args.kwargs["metadata"] == {"usage_hold": {
            "reason": "high_utilization", "until": RESET.isoformat(), "reset_known": True, "window": "seven_day",
            "utilization": 0.95}}
        windows.return_value = []
        await c.wake()
        assert await turn == "answer"
        await c.stop()

    asyncio.run(scenario())


def test_an_unresolvable_schedule_account_is_logged_once_an_hour(monkeypatch, caplog):
    import logging

    from looper.agents import cost_guard

    resolve = AsyncMock(side_effect=RuntimeError("no profile"))
    monkeypatch.setattr(cost_guard, "_schedule_launch", resolve)
    monkeypatch.setattr(cost_guard, "_unresolved_logged", {})
    clock = [1000.0]

    async def scenario():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "time", lambda: clock[0])
        with caplog.at_level(logging.DEBUG, logger=cost_guard.logger.name):
            for _ in range(3):  # three scheduler passes
                assert await cost_guard.schedule_provider({"id": "schedule-a"}) is None
                clock[0] += 15
            errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
            assert len(errors) == 1 and errors[0].exc_info is not None
            assert await cost_guard.schedule_provider({"id": "schedule-b"}) is None  # another schedule: its own log
            clock[0] += 3600
            assert await cost_guard.schedule_provider({"id": "schedule-a"}) is None
            assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 3

    asyncio.run(scenario())
