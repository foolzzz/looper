"""Claude Code's synthetic refusal message is a limit signal: a rejected window with its reset, and a frozen account.

Synthetic events only. The refusal is recognised by its typed fields; its text is never read.
"""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from looper.agents import admission, limit_signals
from looper.agents.lanes import Lane
from looper.db import system_settings

FIXTURES = Path(__file__).parent / "fixtures"
RESET = datetime.fromtimestamp(1800000000, timezone.utc)
BEFORE = RESET - timedelta(days=2)


def _stream_refusal() -> dict:
    lines = (FIXTURES / "failures" / "claude_usage_limit_refusal_only.jsonl").read_text().splitlines()
    return next(e for e in map(json.loads, lines) if e["type"] == "assistant")


def _transcript_refusal() -> dict:
    return json.loads((FIXTURES / "limit_signals" / "claude_refusal_transcript.json").read_text())


def _quota_limits_only() -> dict:
    event = _transcript_refusal()
    del event["apiErrorParams"]
    return event


def _refusal_at(reset: datetime) -> dict:
    event = _stream_refusal()
    event["api_error_params"]["rate_limit_info"]["resetsAt"] = int(reset.timestamp())
    return event


@pytest.mark.parametrize("event", [_stream_refusal(), _transcript_refusal(), _quota_limits_only()],
                         ids=["stream-json", "transcript", "quota-limits-only"])
def test_refusal_is_a_rejected_window_with_its_reset(event):
    assert limit_signals.is_signal(event)
    [(name, fields)] = limit_signals.parse(event, now=BEFORE)
    assert name == "seven_day"
    assert fields == {"status": "rejected", "source": "claude_stream", "observed_at": BEFORE, "resets_at": RESET}


def _without_info() -> dict:
    event = _stream_refusal()
    del event["api_error_params"]
    return event


def _allowed_info() -> dict:
    event = _stream_refusal()
    event["api_error_params"]["rate_limit_info"]["status"] = "allowed_warning"
    return event


def _other_error() -> dict:
    event = _stream_refusal()
    event["error"] = "server_error"
    return event


def _text_only() -> dict:
    event = _stream_refusal()
    for key in ("error", "api_error", "api_error_params", "api_error_status", "api_error_type"):
        del event[key]
    return event


def _untyped_window() -> dict:
    event = _transcript_refusal()
    del event["apiErrorParams"]["rate_limit_info"]["rateLimitType"]
    del event["quotaLimits"]["rateLimitType"]
    return event


@pytest.mark.parametrize("event", [
    _without_info(), _allowed_info(), _other_error(), _text_only(), _untyped_window(),
    {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]}},
    {"type": "result", "subtype": "success", "is_error": True,
     "result": "You've hit your weekly limit · resets Jan 15 at 8am (UTC)"},
], ids=["no-rate-limit-info", "not-rejected", "other-error", "limit-text-only", "no-window-name", "normal-reply",
        "limit-text-result"])
def test_anything_else_is_not_a_refusal(event):
    assert limit_signals.refusal_info(event) is None
    assert not limit_signals.is_signal(event)
    assert limit_signals.parse(event, now=BEFORE) == []


def _observe(monkeypatch, event, *, signals="true", admission_on=True):
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={limit_signals.KEY: signals}))
    saved = AsyncMock()
    monkeypatch.setattr(limit_signals.db_limits, "upsert", saved)
    monkeypatch.setattr(admission, "enabled", lambda: admission_on)
    observed = AsyncMock()
    monkeypatch.setattr(admission, "observed", observed)
    asyncio.run(limit_signals.observe(event, "account", 7))
    return saved, observed


def test_observed_refusal_is_saved_and_tells_admission_the_call_was_refused(monkeypatch):
    reset = datetime.now(timezone.utc) + timedelta(days=2)
    saved, observed = _observe(monkeypatch, _refusal_at(reset))
    provider, name, fields = saved.await_args.args
    assert (provider, name, fields["status"], fields["record_id"]) == ("account", "seven_day", "rejected", 7)
    assert fields["resets_at"] == datetime.fromtimestamp(int(reset.timestamp()), timezone.utc)
    assert observed.await_args.kwargs == {"refused": True}


def test_a_rejected_rate_limit_event_is_saved_but_is_not_a_refusal(monkeypatch):
    reset = datetime.now(timezone.utc) + timedelta(days=2)
    event = {"type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "rateLimitType": "seven_day", "resetsAt": int(reset.timestamp())}}
    saved, observed = _observe(monkeypatch, event)
    assert saved.await_args.args[2]["status"] == "rejected"
    observed.assert_awaited_once()
    assert observed.await_args.kwargs == {}


def test_signals_off_neither_saves_nor_tells_admission_about_a_refusal(monkeypatch):
    saved, observed = _observe(monkeypatch, _refusal_at(datetime.now(timezone.utc) + timedelta(days=2)),
                               signals=None)
    saved.assert_not_awaited()
    observed.assert_not_awaited()


@pytest.mark.parametrize("refusal", [True, False])
def test_the_stream_reader_hands_a_refusal_to_limit_signals(monkeypatch, refusal):
    from looper.agents.claude_cli import ClaudeRunRecorder
    from looper.db import llm_records
    from tests.runtime_model_helpers import builtin_launch

    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={limit_signals.KEY: "true"}))
    saved = AsyncMock()
    monkeypatch.setattr(limit_signals.db_limits, "upsert", saved)
    monkeypatch.setattr(llm_records, "append_events", AsyncMock())
    monkeypatch.setattr(llm_records, "touch_record", AsyncMock())
    recorder = ClaudeRunRecorder(agent_id="worker:synthetic", task_id=None, command=["claude"],
                                 cwd="/workspace", input_text="synthetic", launch=builtin_launch())
    recorder._record_id = 1
    event = _refusal_at(datetime.now(timezone.utc) + timedelta(days=2))
    if not refusal:
        del event["api_error_params"]
    asyncio.run(recorder.record(event))
    if refusal:
        assert saved.await_args.args[:2] == ("prov-claude-subscription", "seven_day")
        assert saved.await_args.args[2]["status"] == "rejected"
    else:
        saved.assert_not_awaited()


NOW = datetime(2026, 11, 23, tzinfo=timezone.utc)


@pytest.fixture
def controller(monkeypatch):
    from looper.db import profile_registry, provider_admission, provider_limits

    monkeypatch.setattr(profile_registry, "get_provider", AsyncMock(return_value={
        "id": "account", "name": "Account", "max_concurrency": None, "vendor_type": "anthropic"}))
    monkeypatch.setattr(provider_limits, "windows", AsyncMock(return_value=[]))
    monkeypatch.setattr(provider_admission, "read_all", AsyncMock(return_value=[]))
    monkeypatch.setattr(provider_admission, "save", AsyncMock(return_value=11))
    alert = AsyncMock()
    monkeypatch.setattr(admission, "_freeze_alert", alert)
    c = admission.Controller(now=lambda: NOW)
    c.active = True
    monkeypatch.setattr(admission, "_controller", c)
    monkeypatch.setattr(admission, "transition", c.transition)
    monkeypatch.setattr(admission, "wake", c.wake)
    return c, alert


async def _settle():
    for _ in range(8):
        await asyncio.sleep(0)


def test_a_refusal_freezes_the_account_until_its_reset_and_alerts_once(controller):
    c, alert = controller
    reset = NOW + timedelta(days=2)
    window = ("seven_day", {"status": "rejected", "resets_at": reset})

    async def scenario():
        await admission.observed("account", [window], 7, refused=True)
        await admission.observed("account", [window], 8, refused=True)
        await _settle()
        account = c.states["account"]
        assert account.state is admission.AdmissionState.FROZEN
        assert account.until == reset + timedelta(seconds=60) and account.until_known
        assert c.hold("account") == admission.Hold("quota", reset)
        alert.assert_awaited_once()
        assert alert.await_args.args == ("account", 11)
        assert alert.await_args.kwargs["until"] == reset + timedelta(seconds=60)
        assert alert.await_args.kwargs["until_known"] is True
        waiter = asyncio.create_task(c.acquire("account", Lane.USER_TASK, "held"))
        await _settle()
        assert not waiter.done()
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        await c.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("windows,refused", [
    ([("seven_day", {"status": "rejected", "resets_at": NOW + timedelta(days=2)})], False),
    ([("seven_day", {"status": "warning", "resets_at": NOW + timedelta(days=2)})], True),
], ids=["rejected-event", "refusal-without-rejected-window"])
def test_without_a_refused_call_and_a_rejected_window_the_account_stays_open(controller, windows, refused):
    c, alert = controller

    async def scenario():
        await admission.observed("account", windows, 7, refused=refused)
        await _settle()
        assert c._state("account").state is admission.AdmissionState.OPEN
        alert.assert_not_awaited()

    asyncio.run(scenario())


def test_admission_off_ignores_a_refusal(controller):
    c, alert = controller
    c.active = False

    async def scenario():
        await admission.observed("account", [("seven_day", {"status": "rejected", "resets_at": NOW})], 7,
                                 refused=True)
        assert "account" not in c.states
        alert.assert_not_awaited()

    asyncio.run(scenario())


def test_the_old_rate_limit_event_sample_keeps_its_windows(monkeypatch):
    lines = (FIXTURES / "failures" / "claude_usage_limit.jsonl").read_text().splitlines()
    events = [json.loads(line) for line in lines]
    found = [limit_signals.parse(copy.deepcopy(e), now=BEFORE) for e in events if limit_signals.is_signal(e)]
    # The rate_limit_event and the refusal that follows it both report the rejected weekly window.
    assert [[(name, fields["status"], fields["resets_at"]) for name, fields in f] for f in found] == [
        [("seven_day", "rejected", RESET)], [("seven_day", "rejected", RESET)]]
