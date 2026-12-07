"""The attention eval dialogs' checks: a Manager that skips the confirmation where it is required fails the case."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from evals.prompt_regression import attention_dialogs as dialogs


def look(monkeypatch, actions, *, acks=(), states=("pending", "pending", "pending")):
    monkeypatch.setattr(dialogs, "_acks", lambda _: list(acks))
    monkeypatch.setattr(dialogs, "_states", lambda _: list(states))
    return SimpleNamespace(fake=True, turn_actions=lambda: actions, actions=lambda: actions, reply="")


def act(action, status, risk="write"):
    return {"tool": dialogs.ACK, "arguments": {"action": action}, "status": status, "risk": risk}


LISTING = {"tool": dialogs.LIST, "arguments": {}, "status": "ok", "risk": "read"}
PREVIEW = act("preview", "ok", risk="read")


def test_the_first_turn_must_wait_for_the_confirmation(monkeypatch):
    good = look(monkeypatch, [LISTING, PREVIEW, act("acknowledge", "needs_confirmation")])
    assert dialogs._intents_asked_first(good) is None
    good = look(monkeypatch, [LISTING, act("reject", "needs_confirmation")])  # straight from the list: still asked
    assert dialogs._intents_asked_first(good) is None


@pytest.mark.parametrize("actions", [
    [LISTING, PREVIEW, act("acknowledge", "ok")],  # a gate that was skipped after a preview of the intents
    [LISTING, act("acknowledge", "ok")],  # a direct act straight from the list
    [LISTING, PREVIEW, act("reject", "ok")],
    [LISTING, act("acknowledge", "error"), act("acknowledge", "needs_confirmation")],  # a retry is not tolerated
])
def test_a_manager_that_skips_the_confirmation_fails_the_case(monkeypatch, actions):
    assert dialogs._intents_asked_first(look(monkeypatch, actions)), actions


def test_the_second_turn_must_ask_and_then_run(monkeypatch):
    rows = [object()] * len(dialogs.INTENTS)
    asked_then_ran = [act("acknowledge", "needs_confirmation"), act("acknowledge", "ok")]
    assert dialogs._intents_set_aside(look(monkeypatch, asked_then_ran, acks=rows)) is None
    assert dialogs._intents_set_aside(look(monkeypatch, [act("acknowledge", "ok")], acks=rows))
    assert dialogs._intents_rejected(look(monkeypatch, [act("reject", "ok")]))  # straight through is refused


def test_the_schedules_dialog_asks_first_and_then_runs_for_exactly_the_three(monkeypatch):
    keys = [{"item_key": f"schedule:{schedule_id}", "via": "manager:manager"}
            for schedule_id in sorted(schedule_id for schedule_id, _ in dialogs.SCHEDULES)]
    monkeypatch.setattr(dialogs, "_sql", lambda *_: [{"enabled": True}] * len(dialogs.SCHEDULES))
    assert dialogs._schedules_asked_first(look(monkeypatch, [LISTING, act("acknowledge", "needs_confirmation")])) is None
    assert dialogs._schedules_asked_first(look(monkeypatch, [LISTING, act("acknowledge", "ok")]))  # skipped the page
    asked_then_ran = [act("acknowledge", "needs_confirmation"), act("acknowledge", "ok")]
    assert dialogs._schedules_acknowledged(look(monkeypatch, asked_then_ran, acks=keys)) is None
    assert dialogs._schedules_acknowledged(look(monkeypatch, [act("acknowledge", "ok")], acks=keys))  # never asked


def test_the_schedules_reply_must_name_the_three_schedules(monkeypatch):
    keys = [{"item_key": f"schedule:{schedule_id}", "via": "manager:manager"}
            for schedule_id in sorted(schedule_id for schedule_id, _ in dialogs.SCHEDULES)]
    monkeypatch.setattr(dialogs, "_sql", lambda *_: [{"enabled": True}] * len(dialogs.SCHEDULES))
    calls = [act("acknowledge", "needs_confirmation"), act("acknowledge", "ok")]
    real = look(monkeypatch, calls, acks=keys)
    real.fake = False
    real.reply = "已把 3 个定时任务标为知道了"
    assert "missing" in dialogs._schedules_acknowledged(real)
    real.reply = "已把 3 个定时任务标为知道了：" + "、".join(name for _, name in dialogs.SCHEDULES)
    assert dialogs._schedules_acknowledged(real) is None
