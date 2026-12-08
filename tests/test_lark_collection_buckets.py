"""Message-collection bucket accounting, identity enforcement, and reason-graded self-checks (issue #2283)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from looper.agents import api_v1, attention
from looper.agents.bus import MessageBus
from looper.agents.channels import lark_transport
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.chat_routing import RouteAction, RouteDecision
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_cli import LarkCliError
from looper.agents.channels.lark_inbox import CatchupDropReason, LarkInbox
from looper.agents.channels.registry import ChannelRegistry
from looper.agents.v1_domains import status as v1_status
from test_lark_catchup import (  # noqa: F401  (autouse fixture isolates chat observation)
    HistoryTransport, adapter, catchup_done, history_message, isolate_observation, seed_boundary,
)
from test_lark_transport import BOT_ID, OPEN_ID, OTHER_ID, StubTransport

CHAT_MAIN = "oc_synthetic_group"
CHAT_SILENT = "oc_synthetic_silent"
CHAT_CLOSED = "oc_synthetic_closed"


def _oversized_marker(message_id: str = "om_big", chat_id: str = "oc_dm", chat_type: str = "p2p",
                      sender_id: str = OPEN_ID, size: int = 300_000) -> dict[str, Any]:
    return {"type": lark_transport.OVERSIZED_EVENT, "message_id": message_id, "chat_id": chat_id,
            "chat_type": chat_type, "sender_id": sender_id, "size": size, "limit": 65_536}


def _raw_item(message_id: str, text: str, *, sender: str = OPEN_ID, deleted: bool = False,
              chat_id: str = "oc_dm") -> dict[str, Any]:
    return {"message_id": message_id, "msg_type": "text", "chat_id": chat_id, "deleted": deleted,
            "sender": {"id": sender, "sender_type": "user"}, "mentions": [],
            "body": {"content": json.dumps({"text": text})}, "create_time": "1780000000000"}


class _OversizedStub(StubTransport):
    def __init__(self, events: list[dict[str, Any]],
                 read: Callable[[str], list[dict[str, Any]]] | None = None,
                 *, has_reader: bool = True) -> None:
        super().__init__()
        self._events = events
        self._read = read
        self.reads: list[str] = []
        self.consumer_started = asyncio.Event()
        self.delivered = asyncio.Event()
        if not has_reader:
            self.get_message = None  # type: ignore[assignment]

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        self.consumer_started.set()
        for event in self._events:
            yield event
        self.delivered.set()
        await asyncio.Event().wait()

    async def get_message(self, message_id: str, *, timeout: float) -> list[dict[str, Any]]:
        self.reads.append(message_id)
        if self._read is None:
            raise LarkCliError("synthetic read error")
        return self._read(message_id)

    async def _history_chat_type(self, chat_id: str) -> str:
        return "p2p"


# --- Test 1: every bucket + ignored sub-buckets satisfy the identity on the numbers ---


def test_catchup_buckets_identity_holds_across_every_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        now = time.time()
        await seed_boundary(tmp_path, now - 60)
        inbox = await LarkInbox.open(tmp_path / ".local/lark/channel-lark/inbox.sqlite3")
        try:
            await inbox.finish("om_dup")
        finally:
            await inbox.close()

        async def chats(self: LarkChannelAdapter) -> list[str]:
            return [CHAT_MAIN, CHAT_SILENT, CHAT_CLOSED]

        monkeypatch.setattr(LarkChannelAdapter, "_catchup_chats", chats)
        transport = HistoryTransport()
        transport.pages[CHAT_MAIN] = [{
            "chat_type": "group",
            "has_more": False,
            "messages": [
                history_message("om_handled", at=now - 30),
                history_message("om_dup", at=now - 29),
                history_message("om_too_old", at=now - 120),
                history_message("om_failure", at=now - 28, create_time="not-a-timestamp"),
                history_message("om_deleted", at=now - 27, deleted=True),
                history_message("om_after_end", at=now + 120),
                history_message("om_not_mentioned", at=now - 26, mentioned=False),
                history_message("om_own", at=now - 25, sender={"id": BOT_ID, "sender_type": "app"}),
                history_message("om_not_admitted", at=now - 24, sender={"id": OTHER_ID, "sender_type": "user"}),
            ],
        }]
        transport.pages[CHAT_SILENT] = [{
            "chat_type": "group",
            "has_more": False,
            "messages": [history_message("om_silent", at=now - 23)],
        }]
        transport.pages[CHAT_CLOSED] = [{
            "chat_type": "group",
            "has_more": False,
            "messages": [history_message("om_closed", at=now - 22)],
        }]

        def resolve(_channel: str, chat_id: str) -> RouteDecision:
            if chat_id == CHAT_SILENT:
                return RouteDecision(RouteAction.SILENT, "manager-helper", True)
            if chat_id == CHAT_CLOSED:
                return RouteDecision(RouteAction.ADMIT, "manager-closed", True)
            return RouteDecision(RouteAction.ADMIT, "manager-helper", True)

        instance = LarkChannelAdapter(
            runtime_root=tmp_path,
            transport=transport,
            allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})),
            bot_open_id=BOT_ID,
            manager_running=lambda manager_id: manager_id != "manager-closed",
            resolve_chat=resolve,
        )
        bus = MessageBus(runtime_root=tmp_path)
        try:
            await instance.start(bus)
            await catchup_done(instance, transport)

            stats = getattr(instance, "_last_catchup_stats", None)
            assert stats is not None, "adapter must expose structured catch-up stats"
            assert stats["messages_found"] == 11
            assert stats["handled"] == 1
            assert stats["duplicates"] == 1
            assert stats["too_old"] == 1
            assert stats["failures"] == 1
            assert stats["ignored_deleted"] == 1
            assert stats["ignored_after_window"] == 1
            assert stats["ignored_not_mentioned"] == 1
            assert stats["ignored_own"] == 1
            assert stats["ignored_not_admitted"] == 1
            assert stats["ignored_silent_or_closed"] == 2
            assert stats["ignored"] == (
                stats["ignored_deleted"]
                + stats["ignored_after_window"]
                + stats["ignored_not_mentioned"]
                + stats["ignored_own"]
                + stats["ignored_not_admitted"]
                + stats["ignored_silent_or_closed"]
            ) == 7
            assert stats["messages_found"] == (
                stats["handled"] + stats["duplicates"] + stats["too_old"] + stats["failures"] + stats["ignored"]
            )
            assert stats["unaccounted"] == 0
            # Collection behaviour unchanged: only the admitted, in-window, mentioned message reached the Manager.
            assert [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()] == ["om_handled"]
        finally:
            await instance.stop()
            await bus.shutdown()

    async def bounded() -> None:
        async with asyncio.timeout(10):
            await run()

    asyncio.run(bounded())


# --- Test 2: deliberately mis-bucketed message -> unaccounted == 1 and warning names difference ---


def test_misbucketed_message_sets_unaccounted_and_warns_difference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async def run() -> None:
        now = time.time()
        await seed_boundary(tmp_path, now - 60)
        transport = HistoryTransport()
        transport.pages[CHAT_MAIN] = [{
            "chat_type": "group",
            "has_more": False,
            "messages": [
                history_message("om_ok", at=now - 30),
                history_message("om_uncounted", at=now - 25),
            ],
        }]
        instance = adapter(tmp_path, transport)
        original_handle = instance._handle_lark_event

        async def skip_one_bucket(event: dict[str, Any]) -> Any:
            if event.get("message_id") == "om_uncounted":
                # Deliberately return "ignored" without recording an ignore reason so incrementing is skipped.
                return "ignored"
            return await original_handle(event)

        monkeypatch.setattr(instance, "_handle_lark_event", skip_one_bucket)
        bus = MessageBus(runtime_root=tmp_path)
        try:
            with caplog.at_level(logging.WARNING, logger="looper.agents.channels.lark"):
                await instance.start(bus)
                await catchup_done(instance, transport)

            stats = getattr(instance, "_last_catchup_stats", None)
            assert stats is not None, "adapter must expose structured catch-up stats"
            assert stats["messages_found"] == 2
            assert stats["handled"] == 1
            assert stats["unaccounted"] == 1
            warnings = [record.message for record in caplog.records if record.levelno == logging.WARNING]
            assert any("unaccounted=1" in message or "diff=+1" in message for message in warnings), warnings
        finally:
            await instance.stop()
            await bus.shutdown()

    async def bounded() -> None:
        async with asyncio.timeout(10):
            await run()

    asyncio.run(bounded())


def test_stopping_mid_message_accounts_for_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async def run() -> None:
        now = time.time()
        await seed_boundary(tmp_path, now - 60)
        transport = HistoryTransport()
        transport.pages[CHAT_MAIN] = [{
            "chat_type": "group", "has_more": False,
            "messages": [history_message("om_interrupted", at=now - 20)],
        }]
        instance = adapter(tmp_path, transport)
        entered = asyncio.Event()

        async def suspend_message(event: dict[str, Any]) -> None:
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(instance, "_handle_lark_event", suspend_message)
        bus = MessageBus(runtime_root=tmp_path)
        try:
            async with asyncio.timeout(10):
                await instance.start(bus)
                try:
                    await entered.wait()
                finally:
                    await instance.stop()
            stats = instance._last_catchup_stats
            assert stats is not None
            assert stats["unaccounted"] == 0
            assert stats["messages_found"] == stats["interrupted"] == 1
            assert all(stats[bucket] == 0 for bucket in ("handled", "duplicates", "too_old", "failures", "ignored"))
            assert not any("lark_catchup accounting mismatch" in record.message for record in caplog.records)
        finally:
            await bus.shutdown()

    asyncio.run(run())


# --- Test 3: too_old / stale / boundary_expired -> warning carrying reason, not marked a problem ---


@pytest.mark.parametrize("kind,reason", [
    ("window", "stale"),
    ("window", "boundary_expired"),
    ("record", "too_old"),
    ("record", "boundary_expired"),
])
def test_age_skip_reasons_are_self_check_warnings_with_reason_not_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, reason: str,
) -> None:
    registry = ChannelRegistry(MessageBus(runtime_root=tmp_path))
    if kind == "window":
        catchup: dict[str, Any] = {
            "pending": 0,
            "dropped": 1,
            "windows": [{
                "chat_id": CHAT_MAIN, "start": 100.0, "end": 200.0, "state": "dropped",
                "attempts": 0, "reason": reason, "recorded_at": 300.0,
            }],
        }
    else:
        catchup = {
            "pending": 0,
            "dropped": 1,
            "windows": [],
            "unhandled": [{
                "record_id": "r1", "chat_id": CHAT_MAIN, "chat_name": "Synthetic Group",
                "message_count": 2, "oldest": 100.0, "newest": 200.0, "reason": reason,
                "detail": reason, "window_keys": [], "recorded_at": 300.0, "notified_at": None,
            }],
        }
    monkeypatch.setattr(registry, "list_channels", lambda: [{"channel_id": "channel-lark", "catchup": catchup}])
    monkeypatch.setattr(attention, "_catchup_checks", registry.catchup_checks)

    (check,) = registry.catchup_checks()
    assert check["status"] == "warn"
    assert reason in check["label"]
    assert reason in check["detail"]
    assert not any(item["status"] == "fail" for item in registry.catchup_checks())
    assert asyncio.run(attention._catchup_items()) == []


# --- Test 4: retry_exhausted / permission / pagination / page_cap / too_large stay failures ---


@pytest.mark.parametrize("reason", [
    "retry_exhausted", "permission", "pagination", "page_cap", "too_large", "fetch_failed",
])
def test_failure_reasons_stay_self_check_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str,
) -> None:
    registry = ChannelRegistry(MessageBus(runtime_root=tmp_path))
    catchup = {
        "pending": 0,
        "dropped": 1,
        "windows": [{
            "chat_id": CHAT_MAIN, "start": 100.0, "end": 200.0, "state": "dropped",
            "attempts": 10 if reason == "retry_exhausted" else 0,
            "reason": reason, "recorded_at": 300.0,
        }],
    }
    monkeypatch.setattr(registry, "list_channels", lambda: [{"channel_id": "channel-lark", "catchup": catchup}])
    monkeypatch.setattr(attention, "_catchup_checks", registry.catchup_checks)

    (check,) = registry.catchup_checks()
    assert check["status"] == "fail"
    assert reason in check["label"]
    assert reason in check["detail"]
    items = asyncio.run(attention._catchup_items())
    assert len(items) == 1
    if reason == "too_large":
        assert "smaller parts" in check["fix"]
    else:
        assert "smaller parts" not in check["fix"]


@pytest.mark.parametrize("detail", ["retry_exhausted", "permission", "pagination", "page_cap"])
def test_failure_unhandled_records_stay_self_check_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, detail: str,
) -> None:
    registry = ChannelRegistry(MessageBus(runtime_root=tmp_path))
    catchup = {
        "pending": 0,
        "dropped": 1,
        "windows": [],
        "unhandled": [{
            "record_id": "rf1", "chat_id": CHAT_MAIN, "chat_name": "Synthetic Group",
            "message_count": None, "oldest": 100.0, "newest": 200.0, "reason": "failure",
            "detail": detail, "window_keys": ["k1"], "recorded_at": 300.0, "notified_at": None,
        }],
    }
    monkeypatch.setattr(registry, "list_channels", lambda: [{"channel_id": "channel-lark", "catchup": catchup}])
    monkeypatch.setattr(attention, "_catchup_checks", registry.catchup_checks)

    (check,) = registry.catchup_checks()
    assert check["status"] == "fail"
    assert detail in check["label"]
    assert len(asyncio.run(attention._catchup_items())) == 1


# --- Test 5: fetch failure records its real reason; too_large only for genuinely over-size messages ---


@pytest.mark.parametrize("scenario,expected_reason", [
    ("permission", "permission"),
    ("timeout", "retry_exhausted"),
    ("transient_error", "retry_exhausted"),
    ("missing_id", "fetch_failed"),
    ("deleted", "fetch_failed"),
    ("no_reader", "fetch_failed"),
    ("genuinely_over_size", "too_large"),
])
def test_oversized_fetch_failure_records_real_reason_not_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, expected_reason: str,
) -> None:
    async def run() -> None:
        monkeypatch.setattr("looper.agents.channels.lark._OVERSIZED_FETCH_SECONDS", 1.0)

        async def chats(self: LarkChannelAdapter) -> list[str]:
            return []

        monkeypatch.setattr(LarkChannelAdapter, "_catchup_chats", chats)

        def reader(message_id: str) -> list[dict[str, Any]]:
            if scenario == "permission":
                raise LarkCliError("missing scope", code=99991672)
            if scenario == "timeout":
                raise TimeoutError("read timed out")
            if scenario == "transient_error":
                raise LarkCliError("temporary failure")
            if scenario == "deleted":
                return [_raw_item(message_id, "short", deleted=True)]
            return [_raw_item(message_id, "x" * 70_000)]

        marker = _oversized_marker(message_id="" if scenario == "missing_id" else "om_big")
        transport = _OversizedStub([marker], read=reader, has_reader=scenario != "no_reader")
        instance = LarkChannelAdapter(
            runtime_root=tmp_path,
            transport=transport,
            allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})),
            bot_open_id=BOT_ID,
            manager_running=lambda _: True,
            resolve_chat=lambda *_: RouteDecision(RouteAction.ADMIT, "manager-helper", True),
            max_event_bytes=65_536,
        )
        bus = MessageBus(runtime_root=tmp_path)
        try:
            async with asyncio.timeout(15):
                await instance.start(bus)
                await transport.delivered.wait()
                await asyncio.sleep(0.3)
                health = instance.healthcheck()
                (window,) = health["catchup"]["windows"]
                assert window["reason"] == expected_reason
                if scenario != "genuinely_over_size":
                    assert window["reason"] != "too_large"
                # Schema accepts every recorded reason.
                channel_payload = {"channel_id": "channel-lark", "channel_type": "lark", **health}
                api_v1.validate_arguments(v1_status._CHANNELS["additionalProperties"], channel_payload)
        finally:
            await instance.stop()
            await bus.shutdown()

    asyncio.run(run())


# --- Test 6: dropped keeps the exact same definition and number ---


def test_dropped_counter_definition_and_value_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        now = time.time()
        await seed_boundary(tmp_path, now - 60)

        async def operator_sender_id(_channel_id: str) -> str | None:
            return None

        async def chat_names(_channel_id: str, _chat_ids: Any) -> dict[str, str]:
            return {CHAT_MAIN: "Synthetic Group"}

        monkeypatch.setattr("looper.agents.operator_identity.operator_sender_id", operator_sender_id)
        monkeypatch.setattr("looper.db.chat_bindings.chat_names", chat_names)

        transport = HistoryTransport()
        # 2 too_old messages addressed to the bot (1 empty-key unhandled record),
        # plus ignored messages (deleted, unmentioned, own) and 1 handled message.
        transport.pages[CHAT_MAIN] = [{
            "chat_type": "group",
            "has_more": False,
            "messages": [
                history_message("om_old_1", at=now - 300),
                history_message("om_old_2", at=now - 250),
                history_message("om_del", at=now - 25, deleted=True),
                history_message("om_unm", at=now - 24, mentioned=False),
                history_message("om_own", at=now - 23, sender={"id": BOT_ID, "sender_type": "app"}),
                history_message("om_live", at=now - 20),
            ],
        }]
        instance = adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        try:
            await instance.start(bus)
            await catchup_done(instance, transport)

            # Also add one persisted dropped window (e.g. permission).
            assert instance._inbox is not None
            await instance._inbox.drop_window(CHAT_MAIN, now - 50, now - 40, CatchupDropReason.PERMISSION)
            status = await instance._inbox.catchup_status()
            instance._catchup_status = status
            health = instance.healthcheck()["catchup"]

            dropped_windows = sum(w["state"] == "dropped" for w in health["windows"])
            empty_key_records = sum(not r["window_keys"] for r in health.get("unhandled", []))
            assert dropped_windows == 1
            assert empty_key_records == 1
            assert status["dropped"] == health["dropped"] == dropped_windows + empty_key_records == 2

            # Verify dropped is NOT part of the per-message identity.
            stats = getattr(instance, "_last_catchup_stats", None)
            assert stats is not None
            assert stats["messages_found"] == 6
            assert stats["handled"] == 1
            assert stats["too_old"] == 2
            assert stats["ignored"] == 3
            assert "dropped" not in stats
            assert stats["messages_found"] == (
                stats["handled"] + stats["duplicates"] + stats["too_old"] + stats["failures"] + stats["ignored"]
            )
        finally:
            await instance.stop()
            await bus.shutdown()

    async def bounded() -> None:
        async with asyncio.timeout(10):
            await run()

    asyncio.run(bounded())
