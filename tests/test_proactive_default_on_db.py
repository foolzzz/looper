"""The five proactive-message switches default on: ``delivery.enabled``, ``morning_brief.enabled``,
``reminders.enabled``, ``status_card.enabled`` and ``attention.enabled``.

A missing settings row now means on; only the stored string ``false`` restores each capability's old off path
(and any other stored value stays off, as before). Every switch is class b: on an install whose precondition is
missing (no channel, no operator, no data) it must stay quiet — no post, no decision row, no Needs-you item and no
warning. Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from looper.agents import attention, chat_settings, morning_brief, reminders, status_card
from looper.agents.channels.base import PostOutcome, PostReceipt
from looper.db import connection, reminders as reminder_store
from tests.db_support import DSN, run_db, run_with_channel_configs, v1_api

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

UTC = timezone.utc
ZONE = "America/Los_Angeles"
OP = "ou_operatorsynthetic"
# A workday at the brief's 09:15 local send time (Monday 2026-11-23 in Los Angeles).
MONDAY = datetime(2026, 11, 23, 9, 15, tzinfo=ZoneInfo(ZONE))


class _Channel:
    """The channel registry's post: records posts; a test that expects silence never gives it a call."""

    def __init__(self, *outcomes: PostOutcome) -> None:
        self.outcomes, self.posts = list(outcomes), []

    async def post(self, channel_id: str, target: Any, text: str, *, reply_to: str | None = None,
                   idempotency_key: str | None = None, proactive: Any = None) -> PostReceipt:
        self.posts.append({"channel_id": channel_id, "to": target.id, "text": text, "key": idempotency_key})
        outcome = self.outcomes.pop(0) if self.outcomes else PostOutcome.SENT
        if outcome is PostOutcome.SENT:
            return PostReceipt(True, external_ids=(f"om_{len(self.posts)}",))
        return PostReceipt(False, error=f"the channel answered {outcome.value}", outcome=outcome)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


async def _put(pool: Any, key: str, value: str) -> None:
    await pool.execute("INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                       "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", key, value)


async def _operator(pool: Any, *, enabled: bool = True, channel_id: str = "channel-lark", who: str = OP) -> None:
    await pool.execute("UPDATE channel_configs SET enabled = $2, config = $3 WHERE channel_id = $1", channel_id,
                       enabled, json.dumps({"allowed_open_ids": [who], "operator_sender_id": who}))


def test_a_missing_row_turns_every_switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        monkeypatch.setattr(attention, "_status_checks", None)
        assert await pool.fetchval("SELECT count(*) FROM system_settings") == 0
        await chat_settings.load()
        assert chat_settings.delivery_enabled() is True
        assert chat_settings.morning_brief_enabled() is True
        assert await reminders.enabled() is True
        assert await attention.enabled() is True
        # The card keeps its pre-load off state until load applies the stored (missing) value.
        status_card.set_enabled(False)
        await chat_settings.load()
        assert status_card.enabled() is True

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("key", "reader"), [
    ("delivery.enabled", "delivery"),
    ("morning_brief.enabled", "morning_brief"),
    ("reminders.enabled", "reminders"),
    ("attention.enabled", "attention"),
    ("status_card.enabled", "status_card"),
])
def test_explicit_false_keeps_the_old_off_path(monkeypatch: pytest.MonkeyPatch, key: str, reader: str) -> None:
    async def test(pool: Any) -> None:
        monkeypatch.setattr(attention, "_status_checks", None)
        await _put(pool, key, "false")
        await chat_settings.load()
        if reader == "delivery":
            assert chat_settings.delivery_enabled() is False
        elif reader == "morning_brief":
            assert chat_settings.morning_brief_enabled() is False
        elif reader == "reminders":
            assert await reminders.enabled() is False
        elif reader == "attention":
            assert await attention.enabled() is False
        else:
            assert status_card.enabled() is False

    run_db(test, monkeypatch)


def test_explicit_true_and_a_garbage_value(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        for key in ("delivery.enabled", "morning_brief.enabled", "reminders.enabled", "attention.enabled",
                    "status_card.enabled"):
            await _put(pool, key, "true")
        await chat_settings.load()
        assert (chat_settings.delivery_enabled() and chat_settings.morning_brief_enabled()
                and await reminders.enabled() and await attention.enabled() and status_card.enabled())
        for key in ("delivery.enabled", "morning_brief.enabled", "reminders.enabled", "attention.enabled",
                    "status_card.enabled"):
            await _put(pool, key, "garbage")
        await chat_settings.load()
        assert not (chat_settings.delivery_enabled() or chat_settings.morning_brief_enabled()
                    or await reminders.enabled() or await attention.enabled() or status_card.enabled())

    run_db(test, monkeypatch)


def test_explicit_off_morning_brief_and_reminders_never_open_the_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """The old off path, byte for byte: a tick reads the in-memory switch and stops before any pool acquisition."""
    async def test(pool: Any) -> None:
        await _put(pool, "morning_brief.enabled", "false")
        await _put(pool, "reminders.enabled", "false")
        await chat_settings.load()

        def refuse_pool(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("an explicit-off tick must not open the database")

        monkeypatch.setattr(connection, "get_pool", refuse_pool)
        channel = _Channel()
        await morning_brief.MorningBriefService(channel, clock=_Clock(MONDAY)).run_once()
        await reminders.ReminderService(channel, clock=_Clock(MONDAY)).run_once()
        assert channel.posts == []

    run_db(test, monkeypatch)


def test_explicit_off_attention_and_status_card_answer_conflict(monkeypatch: pytest.MonkeyPatch,
                                                                tmp_path: Any) -> None:
    async def test(pool: Any) -> None:
        await _put(pool, "attention.enabled", "false")
        await _put(pool, "status_card.enabled", "false")
        await chat_settings.load()
        async with v1_api(tmp_path, pool) as call:
            status, answer = await call("attention.summary")
            assert status == 409 and answer["error"]["code"] == "conflict", answer
            status, answer = await call("status_card.get")
            assert status == 409 and answer["error"]["code"] == "conflict", answer
        assert status_card.ephemeral_status("/status", target_type="manager") is False

    run_db(test, monkeypatch)


def test_explicit_off_delivery_sends_without_a_decision_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """With delivery.enabled explicitly false a due reminder is still sent, exactly as on the old default-off
    install: no ``proactive_deliveries`` decision and the delivery decide() call is never made."""
    async def test(pool: Any) -> None:
        from looper.agents import proactive_delivery as delivery

        await _operator(pool)
        await _put(pool, "reminders.enabled", "true")
        await _put(pool, "delivery.enabled", "false")
        await chat_settings.load()
        assert chat_settings.delivery_enabled() is False

        async def refuse_decide(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("the delivery layer must not decide while explicitly off")

        monkeypatch.setattr(delivery, "decide", refuse_decide)
        now = datetime.now(UTC)
        await reminder_store.create(text="看 PR", due_at=now - timedelta(seconds=5), timezone=ZONE,
                                    channel_id="channel-lark", chat=OP, created_channel="lark",
                                    created_message_id="m-0")
        channel = _Channel()
        await reminders.ReminderService(channel, clock=_Clock(now)).run_once()
        assert len(channel.posts) == 1
        assert await pool.fetchval("SELECT count(*) FROM proactive_deliveries") == 0

    run_with_channel_configs(test, monkeypatch)


def test_a_default_on_morning_brief_without_an_operator_is_quiet(monkeypatch: pytest.MonkeyPatch,
                                                                 caplog: pytest.LogCaptureFixture) -> None:
    """No channel names an operator: the due tick records one skip row, sends and decides nothing, and logs no
    warning or error."""
    async def test(pool: Any) -> None:
        await chat_settings.load()  # no row: the brief is on by default
        channel = _Channel()
        with caplog.at_level(logging.WARNING):
            await morning_brief.MorningBriefService(channel, clock=_Clock(MONDAY)).run_once()
        assert channel.posts == []
        assert await pool.fetchval("SELECT count(*) FROM proactive_deliveries") == 0
        rows = await pool.fetch("SELECT local_date, channel_id, chat, status FROM morning_briefs")
        assert [dict(row) for row in rows] == [{
            "local_date": MONDAY.date(), "channel_id": "", "chat": "", "status": "skipped"}]
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]

    run_with_channel_configs(test, monkeypatch)


def test_default_on_reminders_without_data_are_quiet(monkeypatch: pytest.MonkeyPatch,
                                                     caplog: pytest.LogCaptureFixture) -> None:
    """No reminder rows: the tick only reads, sends and settles nothing, and logs no warning or error."""
    async def test(pool: Any) -> None:
        assert await reminders.enabled() is True  # no row: on by default
        channel = _Channel()
        with caplog.at_level(logging.WARNING):
            await reminders.ReminderService(channel, clock=_Clock(datetime.now(UTC))).run_once()
        assert channel.posts == []
        assert await pool.fetchval("SELECT count(*) FROM reminders") == 0
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]

    run_with_channel_configs(test, monkeypatch)


def test_a_default_on_attention_summary_without_items_is_quiet(monkeypatch: pytest.MonkeyPatch,
                                                               caplog: pytest.LogCaptureFixture) -> None:
    """An empty install reads a zero-item summary, stores nothing and logs no warning or error."""
    async def test(pool: Any) -> None:
        monkeypatch.setattr(attention, "_status_checks", None)
        assert await attention.enabled() is True  # no row: on by default
        with caplog.at_level(logging.WARNING):
            summary = await attention.collect()
        assert summary["total"] == 0
        assert not [section for section in summary["sections"] if section["state"] == "error"]
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
        assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key = $1",
                                   attention.ENABLED_KEY) == 0

    run_db(test, monkeypatch)


def test_a_default_on_status_card_refuses_a_non_operator_quietly(monkeypatch: pytest.MonkeyPatch) -> None:
    """The card is on with no row, but a chat that is not the operator's own gets the refusal and no snapshot is
    built (no model, no post)."""
    from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address

    async def test(pool: Any) -> None:
        await chat_settings.load()
        assert status_card.enabled() is True

        async def refuse_snapshot(**_kwargs: Any) -> Any:
            raise AssertionError("a non-operator /status must not build the card")

        monkeypatch.setattr(status_card, "snapshot", refuse_snapshot)
        source = channel_address("telegram")
        envelope = MessageEnvelope.create(
            source=source, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
            payload={"text": "/status", "channel_context": {"chat_id": 99, "user_id": 8}},
            correlation_id="c-1")
        reply = await status_card.command_reply(
            envelope, fleet=SimpleNamespace(), task_router=SimpleNamespace(), worker_pool=None,
            now=datetime.now(UTC))
        assert reply == status_card.FORBIDDEN

    run_with_channel_configs(test, monkeypatch)


@pytest.mark.parametrize(("key", "operation"), [
    ("delivery.enabled", "proactive_delivery.get"),
    ("morning_brief.enabled", "morning_brief.get"),
    ("reminders.enabled", "reminders_settings.get"),
    ("status_card.enabled", "status_card_settings.get"),
    ("attention.enabled", "attention.settings_get"),
])
@pytest.mark.parametrize(("stored", "enabled", "source"), [
    (None, True, "default"),
    ("false", False, "stored"),
    ("true", True, "stored"),
], ids=["missing", "stored-false", "stored-true"])
def test_each_read_names_default_or_stored(monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
                                           key: str, operation: str, stored: str | None,
                                           enabled: bool, source: str) -> None:
    async def test(pool: Any) -> None:
        if stored is not None:
            await _put(pool, key, stored)
        await chat_settings.load()
        async with v1_api(tmp_path, pool) as call:
            status, answer = await call(operation)
            assert status == 200, answer
            assert answer["result"]["enabled"] is enabled
            assert answer["result"]["source"] == source

    run_db(test, monkeypatch)


def test_attention_reset_logs_effective_value(monkeypatch: pytest.MonkeyPatch,
                                               caplog: pytest.LogCaptureFixture) -> None:
    async def test(pool: Any) -> None:
        await _put(pool, attention.ENABLED_KEY, "false")
        caplog.set_level(logging.INFO, logger="looper.agents.attention")
        assert await attention.update(None) == {"enabled": True, "source": "default"}
        assert any(record.name == "looper.agents.attention" and record.getMessage()
                   == "attention setting updated enabled=True reset=True" for record in caplog.records)

    run_db(test, monkeypatch)
