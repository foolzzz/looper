"""Acknowledging what "needs you" lists, without a database: when an acknowledged item shows again, what a
selector may ask for, and the texts (``test_attention_acks_db`` has the stored behaviour)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from looper.agents import attention, attention_acks
from looper.agents.ops import ErrorCode, OpError

NOW = datetime(2030, 1, 10, 12, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


def item(key, **facts):
    return {"key": key, "title": "t", "context": "", "since": NOW - 3 * HOUR, "href": None, "ref": None, "facts": facts}


def ack(kind, it, *, age=HOUR, failed_run=None):
    return {"item_key": it["key"], "fingerprint": attention_acks.fingerprint(kind, it, failed_run=failed_run),
            "acked_at": NOW - age}


# (kind, facts when acknowledged, facts now, age of the acknowledgement, failed run then, failed run now, shows again)
RULES = [
    ("schedules", {"alerts": ["failures"]}, {"alerts": ["failures"]}, 2 * HOUR, "r1", "r1", False),
    ("schedules", {"alerts": ["failures"]}, {"alerts": ["failures", "stale"]}, HOUR, "r1", "r1", True),  # new alert kind
    ("schedules", {"alerts": ["failures"]}, {"alerts": ["failures"]}, 5 * HOUR, "r1", "r2", False),  # failed again, < 24 h
    ("schedules", {"alerts": ["failures"]}, {"alerts": ["failures"]}, 25 * HOUR, "r1", "r2", True),  # failed since, a day on
    ("schedules", {"alerts": ["failures"]}, {"alerts": ["failures"]}, 25 * HOUR, "r1", "r1", False),  # quiet for a day
    ("logins", {"detail": "expired"}, {"detail": "expired"}, 23 * HOUR, None, None, False),
    ("logins", {"detail": "expired"}, {"detail": "revoked"}, HOUR, None, None, True),  # a different failure
    ("logins", {"detail": "expired"}, {"detail": "expired"}, 25 * HOUR, None, None, True),  # still failing after a day
    ("intents", {"priority": "normal"}, {"priority": "normal"}, 90 * HOUR, None, None, False),  # waits for expiry
    ("intents", {"priority": "normal"}, {"priority": "urgent"}, HOUR, None, None, True),
    ("intents", {"priority": "urgent"}, {"priority": "urgent"}, HOUR, None, None, False),
    ("ledger", {"kind": "pending", "due_at": None, "overdue": False}, {"kind": "pending", "due_at": None, "overdue": False},
     HOUR, None, None, False),
    ("ledger", {"kind": "pending", "due_at": None, "overdue": False}, {"kind": "pending", "due_at": None, "overdue": True},
     HOUR, None, None, True),  # became overdue
    ("ledger", {"kind": "pending", "due_at": NOW, "overdue": False},
     {"kind": "pending", "due_at": NOW + 2 * HOUR, "overdue": False}, HOUR, None, None, True),  # due_at moved
    ("deliveries", {"reason": None, "source": "subscription"}, {"reason": None, "source": "subscription"},
     HOUR, None, None, False),
    ("deliveries", {"reason": None, "source": "intent"}, {"reason": "final_notice_retry_exhausted", "source": "intent"},
     HOUR, None, None, True),
    ("deliveries", {"source": "catchup"}, {"source": "catchup"}, 23 * HOUR, None, None, False),
    ("deliveries", {"source": "catchup"}, {"source": "catchup"}, 25 * HOUR, None, None, True),
    ("reminders", {"state": "uncertain"}, {"state": "uncertain"}, 50 * HOUR, None, None, False),
    ("reminders", {"state": "uncertain"}, {"state": "failed"}, HOUR, None, None, True),
    ("vault_commits", {"commit": "a", "reason": "x"}, {"commit": "a", "reason": "x"}, 50 * HOUR, None, None, False),
    ("vault_commits", {"commit": "a", "reason": "x"}, {"commit": "b", "reason": "x"}, HOUR, None, None, True),
    ("vault_commits", {"commit": "a", "reason": "x"}, {"commit": "a", "reason": "y"}, HOUR, None, None, True),
]


@pytest.mark.parametrize("kind,then,now,age,run_then,run_now,again", RULES)
def test_an_acknowledged_item_shows_again_by_the_rule_of_its_kind(kind, then, now, age, run_then, run_now, again):
    before, after = item(f"{kind}:1", **then), item(f"{kind}:1", **now)
    row = ack(kind, before, age=age, failed_run=run_then)
    assert attention_acks.reappears(kind, row, after, NOW, failed_run=run_now) is again


def test_the_message_stream_alert_shows_again_when_its_states_change():
    base = {"source": "message_stream", "kind": "stalled", "open_state": "sent", "recovery_state": None}
    before = item("message-stream:1", **base)
    row = ack("deliveries", before)
    assert attention_acks.reappears("deliveries", row, item("message-stream:1", **base), NOW) is False
    assert attention_acks.reappears("deliveries", row, item("message-stream:1", **{**base, "open_state": "failed"}),
                                    NOW) is True


@pytest.mark.parametrize("kind", sorted(attention_acks.NOT_ACKABLE))
def test_kinds_that_wait_for_a_decision_are_not_ackable_and_name_what_to_do(kind):
    assert kind not in attention_acks.ACKABLE and kind in attention.KINDS
    assert attention_acks.NOT_ACKABLE[kind]
    with pytest.raises(ValueError):
        attention_acks.fingerprint(kind, item("x:1"))


def test_every_section_is_either_ackable_or_names_the_operation_to_use():
    assert set(attention.KINDS) == set(attention_acks.ACKABLE) | set(attention_acks.NOT_ACKABLE)


@pytest.mark.parametrize("kwargs,message", [
    ({}, "either keys or filter"),
    ({"keys": ["a:1"], "filter": {"kinds": ["intents"]}, "expect_count": 1}, "either keys or filter"),
    ({"keys": []}, "keys must be"),
    ({"keys": ["k"] * 21}, "keys must be"),
    ({"filter": {}, "expect_count": 1}, "filter.kinds"),
    ({"filter": {"kinds": ["gates"]}, "expect_count": 1}, "not acknowledgeable: gates"),
    ({"filter": {"kinds": ["intents"], "all": True}, "expect_count": 1}, "filter takes kinds"),
    ({"filter": {"kinds": ["intents"], "older_than_days": 0}, "expect_count": 1}, "filter takes kinds"),
    ({"filter": {"kinds": ["intents"]}}, "needs expect_count"),
    ({"filter": {"kinds": ["intents"]}, "expect_count": True}, "needs expect_count"),
])
def test_a_selector_is_refused_before_anything_is_read(kwargs, message):
    with pytest.raises(OpError) as raised:
        asyncio.run(attention_acks.acknowledge(via="web", operator="operator", **kwargs))
    assert raised.value.code is ErrorCode.INVALID and message in str(raised.value)


def test_the_commands_are_recognised_exactly():
    for text in ("/todo", "/todo@some_bot", "  /todo ", "/todo 知道了 intents", "/todo@bot 知道了 失败的定时任务",
                 "/todo 撤销", "/TODO 撤销"):
        assert attention.is_command(text), text
    for text in ("/todo 知道了", "/todo 撤销 全部", "/todo clear", "/todos", "todo 撤销", "/todo 知道了intents"):
        assert not attention.is_command(text), text


def summary(acknowledged=0):
    sections = [{"kind": "intents", "state": "ok", "count": 1, "error": None, "acknowledged_count": acknowledged,
                 "acknowledged": [], "items": [{"key": "intent:7", "title": "Fix the login page", "context": "开发任务",
                                                "since": NOW, "href": "#intents", "ref": "I-0007",
                                                "facts": {"priority": "urgent"}}]}]
    return {"read_at": NOW, "total": 1, "sections": sections}


def test_the_text_is_unchanged_without_acknowledgements_and_gains_one_line_with_them():
    plain = summary()
    legacy = {**plain, "sections": [{k: v for k, v in s.items() if not k.startswith("acknowledged")}
                                    for s in plain["sections"]]}
    text = attention.summary_text(plain)
    assert text == attention.summary_text(legacy) and "已确认" not in text
    with_acks = attention.summary_text(summary(3))
    assert with_acks == text + "\n\n另有 3 项已确认（在 Needs you 页或用 /todo 撤销 可撤回）"


def test_when_only_acknowledged_items_remain_it_says_nothing_is_pending_and_how_many_are_hidden():
    empty = {"read_at": NOW, "total": 0, "sections": [
        {"kind": "intents", "state": "ok", "count": 0, "error": None, "items": [], "acknowledged_count": 2,
         "acknowledged": []}]}
    assert attention.summary_text(empty) == attention.NOTHING + "\n\n另有 2 项已确认（在 Needs you 页或用 /todo 撤销 可撤回）"


def test_a_source_that_could_not_be_read_is_never_hidden_by_the_acknowledged_line():
    unread = {"read_at": NOW, "total": 0, "sections": [
        {"kind": "intents", "state": "ok", "count": 0, "error": None, "items": [], "acknowledged_count": 1,
         "acknowledged": []},
        {"kind": "logins", "state": "unknown", "count": 0, "items": [], "error": None, "acknowledged_count": 0,
         "acknowledged": []}]}
    text = attention.summary_text(unread)
    assert "登录失效：这里读不到" in text and text.endswith("可撤回）")


def test_the_text_without_acknowledgements_is_pinned_byte_for_byte():
    """The /todo reply and the morning brief's needs section are this function's text, stored in chat history that a
    new Manager session reads back: with nothing acknowledged it must not change."""
    assert attention.summary_text(summary()) == (
        "需要你处理（1 项）：\n\n待处理的意图 1：\n- I-0007 Fix the login page（开发任务，紧急）\n\n"
        "回复「建 I-0007」建任务，「驳回 I-0007」驳回。")
