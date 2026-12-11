"""Focused regression tests for Lark stream ingestion, channel bounds, proactive delivery, and completion notices."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from looper.agents import (
    chat_settings,
    completion_events,
    intent_push,
    intent_rule_delivery,
    mid_turn_input,
    morning_brief,
    proactive_delivery as delivery,
    subscription_runs,
    triage_turn,
)
from looper.agents.channels import lark_bot, outbound, status_line, telegram_inbox
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.tiers.manager import ReplyOutcome
from looper.agents.tiers.turn_token import TurnToken
from looper.db import manager_events as db_manager_events


def test_lark_bot_prefilter_drops_unmentioned_group_and_own_messages(tmp_path: Path) -> None:
    adapter = lark_bot.make_adapter(
        {"app_id": "cli_test", "domain": "feishu"},
        "secret",
        runtime_root=tmp_path,
        allowlist=SenderAllowlist("channel-lark_bot", frozenset({"ou_owner"})),
        on_rejected=None,
        bot_open_id="ou_bot",
    )
    prefilter = adapter._transport.inner._prefilter
    assert prefilter is not None
    # Group chatter without mentioning the bot is dropped before queueing.
    assert prefilter({"chat_type": "group", "sender_id": "ou_owner", "mentions": []}) is False
    assert prefilter({
        "chat_type": "group", "sender_id": "ou_owner",
        "mentions": [{"id": "ou_someone_else", "key": "@_user_1", "name": "Other"}],
    }) is False
    # Own-bot messages and unsupported chat types are dropped.
    assert prefilter({"chat_type": "p2p", "sender_id": "ou_bot", "mentions": []}) is False
    assert prefilter({"chat_type": "topic_group", "sender_id": "ou_owner", "mentions": []}) is False
    # DMs and @bot group mentions pass through.
    assert prefilter({"chat_type": "p2p", "sender_id": "ou_owner", "mentions": []}) is True
    assert prefilter({
        "chat_type": "group", "sender_id": "ou_owner",
        "mentions": [{"id": "ou_bot", "key": "@_user_1", "name": "Bot"}],
    }) is True


def test_gateway_edits_cleans_up_completed_entries_and_bounds_history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outbound, "_EDIT_HISTORY_MAX", 5)

    class Clock:
        def __init__(self) -> None:
            self.now = 0.0

        def __call__(self) -> float:
            return self.now

        async def sleep(self, seconds: float) -> None:
            self.now += seconds
            await asyncio.sleep(0)

    async def main() -> None:
        clock = Clock()
        gateway = outbound.Gateway(
            "test", clock, clock.sleep,
            settings=lambda: {"send_qps": 100, "write_qps": 100, "edit_interval_seconds": 2, "max_in_flight": 4},
        )
        for index in range(12):
            await gateway.edit(f"msg-{index}", AsyncMock(return_value=index))
        # Completed tasks/closures are removed from _edits immediately.
        assert gateway._edits == {}
        # Edit interval history is strictly bounded.
        assert len(gateway._edit_last_at) == 5
        assert list(gateway._edit_last_at) == ["msg-7", "msg-8", "msg-9", "msg-10", "msg-11"]
        # Subsequent edit to a recent message still honors edit_interval_seconds.
        before = clock.now
        await gateway.edit("msg-11", AsyncMock(return_value="again"))
        assert clock.now - before >= 2 - 1e-9
        assert gateway._edits == {}
        await gateway.stop()
        assert gateway._edit_last_at == {}

    asyncio.run(main())


def test_telegram_inbox_prunes_old_processed_rows_and_preserves_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(telegram_inbox, "PROCESSED_KEPT", 5)

    async def main() -> None:
        inbox = await telegram_inbox.TelegramInbox.open(tmp_path / "tg.sqlite3")
        try:
            # Sparse update_ids, including an old pending row (update_id=10) that must survive pruning.
            updates = [{"update_id": 10, "message": {"text": "still pending"}}] + [
                {"update_id": 100 * n, "message": {"text": f"msg-{n}"}} for n in range(1, 10)
            ]
            await inbox.polling_received(updates)
            for n in range(1, 10):
                await inbox.finish(100 * n)
            assert await inbox.processed(10) is False
            # Only the 5 most recent processed rows (500..900) remain; 100..400 were pruned.
            for n in range(1, 5):
                assert await inbox.processed(100 * n) is False
            for n in range(5, 10):
                assert await inbox.processed(100 * n) is True
            pending = await inbox._pending()
            assert len(pending) == 1
        finally:
            await inbox.close()

    asyncio.run(main())


def test_status_lines_stop_cancels_lingering_trailing_tasks() -> None:
    async def main() -> None:
        sent: list[tuple[str, str]] = []
        edited: list[tuple[str, str, str]] = []
        now = [0.0]

        async def send(chat: str, text: str) -> str:
            sent.append((chat, text))
            return "m-1"

        async def edit(chat: str, msg_id: str, text: str) -> None:
            edited.append((chat, msg_id, text))

        lines = status_line.StatusLines(
            channel="channel-lark", send=send, edit=edit, clock=lambda: now[0], interval=30.0,
        )
        await lines.update("corr-1", "oc_1", {"phase": True, "activity": "thinking"})
        now[0] = 1.0
        # Within the 30s interval, schedules a trailing edit task.
        await lines.update("corr-1", "oc_1", {"phase": True, "activity": "tool", "tool": "Read"})
        trailing = lines._open["corr-1"].trailing
        assert trailing is not None and not trailing.done()
        assert lines.tracked() == 1

        await lines.stop()
        assert trailing.done()
        assert lines.tracked() == 0
        assert edited == []

    asyncio.run(main())


def test_lark_dm_last_user_message_at_resolves_ou_to_oc_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    earlier = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
    recent = datetime(2026, 12, 9, 10, 4, tzinfo=timezone.utc)

    async def main() -> None:
        # 1. triage_turn._last_user_message_at
        monkeypatch.setattr(triage_turn.db_tasks, "direct_chat_of", AsyncMock(return_value="oc_dm_from_task"))

        class FakePool:
            async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
                assert args == ("channel-lark_bot", "ou_owner")
                return [{"session_id": "lark_bot:oc_dm_from_direct#manager-1"}]

        monkeypatch.setattr(triage_turn.connection, "get_pool", lambda: FakePool())
        timestamps = {
            "lark_bot:ou_owner": None,
            "lark_bot:oc_dm_from_task": earlier,
            "lark_bot:oc_dm_from_direct": recent,
        }

        async def fake_last_user(session: str) -> datetime | None:
            return timestamps.get(session)

        monkeypatch.setattr(triage_turn.db_chat, "last_user_message_at", fake_last_user)
        found = await triage_turn._last_user_message_at({
            "target_kind": "dm", "channel_id": "channel-lark_bot", "chat": "ou_owner",
        })
        assert found == recent
        monkeypatch.undo()

        # 2. intent_push._last_user_message_at and intent_rule_delivery._last_user_message_at
        seen_session_lists: list[list[str]] = []

        class FakeConn:
            async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
                return [{"session_id": "lark:oc_from_table#manager-x"}]

            async def fetchval(self, query: str, *args: Any) -> Any:
                if "origin_reply_route" in query:
                    return "oc_from_tasks"
                seen_session_lists.append(list(args[0]))
                return recent

        conn = FakeConn()
        assert await intent_push._last_user_message_at(conn, "channel-lark", "ou_owner") == recent
        assert await intent_rule_delivery._last_user_message_at(conn, "channel-lark", "ou_owner") == recent
        for session_list in seen_session_lists:
            assert session_list == ["lark:ou_owner", "lark:oc_from_tasks", "lark:oc_from_table"]

    asyncio.run(main())


def test_subscription_finish_push_handles_sending_segment_without_stop_iteration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ended: list[dict[str, Any]] = []

    async def main() -> None:
        runs = subscription_runs.SubscriptionRuns(
            poster=None, own_apps=AsyncMock(return_value=()), runtime_root=None,
            clock=lambda: datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc),
        )
        monkeypatch.setattr(
            subscription_runs.db_subs, "list_deliveries",
            AsyncMock(return_value=[
                {"segment": 1, "state": "sent", "error": None},
                {"segment": 2, "state": "sending", "error": None},
            ]),
        )
        monkeypatch.setattr(
            subscription_runs.db_subs, "get_run",
            AsyncMock(return_value={"output_text": "digest body", "target_channel": "lark", "target_chat": "ou_1"}),
        )

        async def record_end(run_id: str, **kwargs: Any) -> None:
            ended.append({"run_id": run_id, **kwargs})

        monkeypatch.setattr(runs, "_end", record_end)
        await runs._finish_push("run-1", None)
        assert len(ended) == 1
        assert ended[0]["status"] == "failed"
        assert ended[0]["outcome"] == "failed"
        assert ended[0]["advance"] is True
        assert "message 2 of 2" in ended[0]["error"]

    asyncio.run(main())


def test_subscription_push_stores_body_when_deferred_to_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[tuple[Any, str, dict[str, Any]]] = []
    finished: list[tuple[str, str | None]] = []

    async def fake_store_body(ref: Any, text: str, **kwargs: Any) -> None:
        stored.append((ref, text, kwargs))

    async def main() -> None:
        monkeypatch.setattr(chat_settings, "_delivery_enabled", True)
        monkeypatch.setattr("looper.agents.channels.proactive.store_body", fake_store_body)
        runs = subscription_runs.SubscriptionRuns(
            poster=AsyncMock(), own_apps=AsyncMock(return_value=()), runtime_root=None,
            clock=lambda: datetime(2026, 12, 9, 23, 0, tzinfo=timezone.utc),
        )
        monkeypatch.setattr(
            subscription_runs.db_subs, "get_run",
            AsyncMock(return_value={
                "target_channel": "lark", "target_chat": "ou_owner", "output_text": "重要订阅内容",
            }),
        )
        monkeypatch.setattr(subscription_runs.db_subs, "settle_sending", AsyncMock())
        monkeypatch.setattr(
            subscription_runs.db_subs, "list_deliveries",
            AsyncMock(return_value=[{"segment": 1, "state": "pending", "attempts": 0, "text": "重要订阅内容"}]),
        )
        monkeypatch.setattr(runs, "_refusal", AsyncMock(return_value=None))
        monkeypatch.setattr(
            runs, "_delivery_decision",
            AsyncMock(return_value=delivery.Decision(
                delivery.Outcome.DIGEST, delivery.Reason.QUIET_HOURS, digest_date=date(2026, 12, 10))),
        )

        async def record_finish(run_id: str, refused: str | None) -> None:
            finished.append((run_id, refused))

        monkeypatch.setattr(runs, "_finish_push", record_finish)
        await runs._push("run-digest-1")
        assert len(stored) == 1
        ref, text, kwargs = stored[0]
        assert ref.source.value == "subscription" and ref.source_ref == "run-digest-1"
        assert text == "重要订阅内容"
        assert kwargs == {
            "channel_id": "channel-lark", "chat": "ou_owner", "group": False,
            "dedupe_key": "subscription_run:run-digest-1",
        }
        assert finished == [("run-digest-1", "delivery digest: quiet_hours")]

    asyncio.run(main())


def test_morning_brief_renders_chinese_label_for_triage_digest() -> None:
    text = morning_brief.render(
        day=date(2026, 12, 9),
        needs=None,
        reminders=[],
        digests=[{
            "id": 1, "kind": "triage", "reason": "quiet_hours",
            "decided_at": datetime(2026, 12, 8, 23, 30, tzinfo=timezone.utc),
            "task_id": None, "schedule_id": None, "source_ref": "batch-1",
        }],
        tz=ZoneInfo("UTC"),
    )
    assert text is not None
    assert "- 事件分流（免打扰，12-08 23:30）" in text
    assert "- triage" not in text


def test_mid_turn_web_merged_reply_is_non_persisted_and_ephemeral(tmp_path: Path) -> None:
    async def main() -> None:
        calls: list[dict[str, Any]] = []

        async def fake_send_reply(envelope: MessageEnvelope, text: str, **kwargs: Any) -> None:
            calls.append({"envelope": envelope, "text": text, **kwargs})

        agent = SimpleNamespace(_runtime_root=tmp_path, _send_reply=fake_send_reply)
        mid = mid_turn_input.MidTurnInputs(agent)
        original = MessageEnvelope.create(
            source=channel_address("web"), target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
            payload={"text": "first", "channel_context": {"session_id": "sess-1"}},
            metadata={"origin_channel_id": "channel-web"},
        )
        same_chat_addition = MessageEnvelope.create(
            source=channel_address("web"), target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
            payload={"text": "second", "channel_context": {"session_id": "sess-1"}},
            metadata={"origin_channel_id": "channel-web"},
        )
        cross_chat_addition = MessageEnvelope.create(
            source=channel_address("web"), target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
            payload={"text": "third", "channel_context": {"session_id": "sess-2"}},
            metadata={"origin_channel_id": "channel-web"},
        )
        now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
        running = mid_turn_input.RunningInput(
            token=TurnToken(original.message_id, None, "web", "sess-1", now),
            prepared=SimpleNamespace(envelope=original),
            session=SimpleNamespace(),
            inputs=[
                mid_turn_input.MergedInput(
                    same_chat_addition, TurnToken(same_chat_addition.message_id, None, "web", "sess-1", now),
                    "sess-1", "second",
                ),
                mid_turn_input.MergedInput(
                    cross_chat_addition, TurnToken(cross_chat_addition.message_id, None, "web", "sess-2", now),
                    "sess-2", "third",
                ),
            ],
        )
        mid._turns[original.message_id] = running
        await mid.reply(original, "combined answer", error=None, outcome=ReplyOutcome.ANSWERED)

        assert len(calls) == 2
        assert calls[0]["text"] == mid_turn_input.MERGED_REPLY
        assert calls[0]["persist"] is False and calls[0]["ephemeral"] is True
        assert calls[1]["text"] == "combined answer"
        assert calls[1]["persist"] is True and calls[1]["ephemeral"] is False

    asyncio.run(main())


def test_completion_record_uses_zero_window_for_single_task_and_60s_when_concurrent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_windows: list[float | None] = []

    async def fake_store_record(**kwargs: Any) -> db_manager_events.Recorded:
        recorded_windows.append(kwargs["window_seconds"])
        return db_manager_events.Recorded(
            {"id": 1, "state": kwargs["state"], "reason": kwargs["reason"]}, inserted=True,
        )

    async def main() -> None:
        monkeypatch.setattr(completion_events.store, "record", fake_store_record)
        # No concurrent running tasks -> 0.0s immediate wake.
        monkeypatch.setattr(completion_events, "_has_concurrent_tasks", AsyncMock(return_value=False))
        await completion_events._record(
            "manager", "t1", decide=AsyncMock(return_value=("pending", None)),
            origin="chat", target_kind="dm", channel_id="channel-lark", chat="ou_owner",
            dedupe_key="d1", payload={}, fallback=[],
        )
        # Concurrent running task exists -> WINDOW_SECONDS (60.0s) batching window.
        monkeypatch.setattr(completion_events, "_has_concurrent_tasks", AsyncMock(return_value=True))
        await completion_events._record(
            "manager", "t2", decide=AsyncMock(return_value=("pending", None)),
            origin="chat", target_kind="dm", channel_id="channel-lark", chat="ou_owner",
            dedupe_key="d2", payload={}, fallback=[],
        )
        # Non-pending event -> does not query concurrent tasks (window_seconds=None).
        concurrent_spy = AsyncMock(return_value=False)
        monkeypatch.setattr(completion_events, "_has_concurrent_tasks", concurrent_spy)
        await completion_events._record(
            "manager", "t3", decide=AsyncMock(return_value=("skipped", "off")),
            origin="chat", target_kind="dm", channel_id="channel-lark", chat="ou_owner",
            dedupe_key="d3", payload={}, fallback=[],
        )
        concurrent_spy.assert_not_awaited()
        assert recorded_windows == [0.0, float(db_manager_events.WINDOW_SECONDS), None]

    asyncio.run(main())


def test_manager_events_record_passes_explicit_window_seconds_to_sql() -> None:
    captured_args: list[tuple[Any, ...]] = []

    class FakeDb:
        async def fetchrow(self, query: str, *args: Any) -> dict[str, Any]:
            captured_args.append(args)
            return {"id": 1, "state": "pending", "reason": None, "due_at": datetime.now(timezone.utc)}

    async def main() -> None:
        db = FakeDb()
        await db_manager_events.record(
            manager_id="manager", task_id="t1", origin="chat", target_kind="dm",
            channel_id="channel-lark", chat="ou_owner", dedupe_key="k1",
            payload={}, fallback=[], state="pending", reason=None,
            window_seconds=0.0, pool=db,
        )
        await db_manager_events.record(
            manager_id="manager", task_id="t2", origin="chat", target_kind="dm",
            channel_id="channel-lark", chat="ou_owner", dedupe_key="k2",
            payload={}, fallback=[], state="pending", reason=None,
            pool=db,
        )
        assert captured_args[0][-1] == 0.0
        assert captured_args[1][-1] == float(db_manager_events.WINDOW_SECONDS)

    asyncio.run(main())
