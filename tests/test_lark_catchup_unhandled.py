"""A catch-up pass that could not handle messages leaves one typed record and one operator notice."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from looper.agents.bus import MessageBus
from looper.agents.channels.lark_inbox import CatchupDropReason, LarkInbox
from test_lark_catchup import (  # noqa: F401  (the autouse fixture isolates chat observation)
    HistoryTransport, adapter, catchup_done, history_message, isolate_observation, seed_boundary,
)

CHAT = "oc_synthetic_group"
OPERATOR = "ou_synthetic_operator"


@pytest.fixture(autouse=True)
def operator(monkeypatch: pytest.MonkeyPatch) -> dict[str, str | None]:
    state: dict[str, str | None] = {"id": OPERATOR}

    async def operator_sender_id(channel_id: str) -> str | None:
        return state["id"]

    async def chat_names(channel_id: str, chat_ids: Any) -> dict[str, str]:
        return {CHAT: "Synthetic Group"}

    monkeypatch.setattr("looper.agents.operator_identity.operator_sender_id", operator_sender_id)
    monkeypatch.setattr("looper.db.chat_bindings.chat_names", chat_names)
    return state


def sends(transport: HistoryTransport) -> list[dict[str, Any]]:
    return [call for method, call in transport.calls if method == "send"]


async def run_pass(root: Path, pages: list[dict[str, Any]], *, boundary_age: float) -> tuple[HistoryTransport, dict[str, Any]]:
    now = time.time()
    await seed_boundary(root, now - boundary_age)
    transport = HistoryTransport()
    transport.pages[CHAT] = pages
    instance = adapter(root, transport)
    bus = MessageBus(runtime_root=root)
    try:
        await instance.start(bus)
        await catchup_done(instance, transport)
        return transport, instance.healthcheck()["catchup"]
    finally:
        await instance.stop()
        await bus.shutdown()


def too_old_page(now: float, *ages: int) -> list[dict[str, Any]]:
    return [{"chat_type": "group", "has_more": False, "messages": [
        history_message(f"om_synthetic_old_{age}", at=now - age) for age in ages]}]


def test_too_old_messages_make_one_record_and_one_notice(tmp_path: Path) -> None:
    async def run() -> None:
        now = time.time()
        transport, catchup = await run_pass(tmp_path, too_old_page(now, 300, 250, 200), boundary_age=60)
        (record,) = catchup["unhandled"]
        assert (record["chat_id"], record["chat_name"], record["message_count"], record["reason"]) == (
            CHAT, "Synthetic Group", 3, "too_old")
        assert record["oldest"] == pytest.approx(now - 300, abs=2) and record["newest"] == pytest.approx(now - 200, abs=2)
        (notice,) = sends(transport)
        assert notice["user_id"] == OPERATOR and "chat_id" not in notice
        assert "Synthetic Group" in notice["text"] and "3 条" in notice["text"] and "转发" in notice["text"]
        assert CHAT not in notice["text"]

    asyncio.run(asyncio.wait_for(run(), 10))


def test_restart_replaying_the_same_pass_adds_no_record_and_no_notice(tmp_path: Path) -> None:
    async def run() -> None:
        now = time.time()
        first, _ = await run_pass(tmp_path, too_old_page(now, 300, 250), boundary_age=60)
        again, catchup = await run_pass(tmp_path, too_old_page(now, 300, 250), boundary_age=60)
        assert len(sends(first)) == 1 and sends(again) == []
        assert len(catchup["unhandled"]) == 1 and catchup["unhandled"][0]["message_count"] == 2

    asyncio.run(asyncio.wait_for(run(), 10))


def test_expired_boundary_records_its_reason(tmp_path: Path) -> None:
    async def run() -> None:
        now = time.time()
        transport, catchup = await run_pass(tmp_path, too_old_page(now, 1000), boundary_age=3600)
        reasons = {(record["chat_id"], record["reason"], record["message_count"]) for record in catchup["unhandled"]}
        assert (CHAT, "boundary_expired", 1) in reasons
        # The expired stretch itself has no countable messages and no known chat.
        assert ("", "boundary_expired", None) in reasons
        (notice,) = sends(transport)
        assert "Synthetic Group" in notice["text"] and "条数未知" in notice["text"]
        # Windows the records report are not listed a second time in the self-check.
        assert all(w.get("record_id") for w in catchup["windows"] if w["state"] == "dropped")

    asyncio.run(asyncio.wait_for(run(), 10))


def test_nothing_dropped_leaves_no_record_and_no_notice(tmp_path: Path) -> None:
    async def run() -> None:
        now = time.time()
        pages = [{"chat_type": "group", "has_more": False, "messages": [history_message("om_synthetic_gap", at=now - 30)]}]
        transport, catchup = await run_pass(tmp_path, pages, boundary_age=60)
        assert catchup.get("unhandled", []) == [] and sends(transport) == []

    asyncio.run(asyncio.wait_for(run(), 10))


def test_unaddressed_old_messages_are_not_counted(tmp_path: Path) -> None:
    async def run() -> None:
        now = time.time()
        pages = [{"chat_type": "group", "has_more": False, "messages": [
            history_message("om_synthetic_chatter", at=now - 300, mentioned=False)]}]
        transport, catchup = await run_pass(tmp_path, pages, boundary_age=60)
        assert catchup.get("unhandled", []) == [] and sends(transport) == []

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("target", ["oc_synthetic_group", "", None])
def test_notice_goes_only_to_the_operator(tmp_path: Path, operator: dict[str, str | None], target: str | None) -> None:
    operator["id"] = target

    async def run() -> None:
        transport, catchup = await run_pass(tmp_path, too_old_page(time.time(), 300), boundary_age=60)
        assert sends(transport) == []  # a chat id or no operator is never a destination
        assert len(catchup["unhandled"]) == 1 and catchup["unhandled"][0]["notified_at"] is None

    asyncio.run(asyncio.wait_for(run(), 10))


def test_notice_waits_for_an_operator_and_is_then_sent_once(tmp_path: Path, operator: dict[str, str | None]) -> None:
    operator["id"] = None

    async def run() -> None:
        now = time.time()
        await run_pass(tmp_path, too_old_page(now, 300), boundary_age=60)
        operator["id"] = OPERATOR
        later, _ = await run_pass(tmp_path, [{"chat_type": "group", "has_more": False, "messages": []}], boundary_age=60)
        again, _ = await run_pass(tmp_path, [{"chat_type": "group", "has_more": False, "messages": []}], boundary_age=60)
        assert len(sends(later)) == 1 and sends(again) == []

    asyncio.run(asyncio.wait_for(run(), 10))


def test_failed_window_is_a_failure_record_with_unknown_count(tmp_path: Path) -> None:
    async def run() -> None:
        inbox = await LarkInbox.open(tmp_path / "inbox.sqlite3")
        try:
            started = time.time() - 1
            await inbox.drop_window(CHAT, 100.0, 200.0, CatchupDropReason.PERMISSION)
            (record,) = await inbox.record_unhandled("pass1", started, {}, {CHAT: "Synthetic Group"}, expired=False)
            assert (record["reason"], record["detail"], record["message_count"]) == ("failure", "permission", None)
            assert (record["oldest"], record["newest"]) == (100.0, 200.0)
            assert await inbox.record_unhandled("pass2", started, {}, {}, expired=False) == []
            assert len(await inbox.claim_notice()) == 1 and await inbox.claim_notice() == []
        finally:
            await inbox.close()

    asyncio.run(run())


def test_acknowledged_record_stops_failing_in_the_self_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timezone

    from looper.agents import attention
    from looper.agents.channels.registry import ChannelRegistry

    record = {"record_id": "r1", "chat_id": CHAT, "chat_name": "Synthetic Group", "message_count": None,
              "oldest": 100.0, "newest": 200.0, "reason": "failure", "detail": "permission"}
    registry = ChannelRegistry(MessageBus(runtime_root=tmp_path))
    monkeypatch.setattr(registry, "list_channels", lambda: [
        {"channel_id": "channel-lark", "catchup": {"windows": [], "unhandled": [record]}}])
    (check,) = registry.catchup_checks()
    assert check["status"] == "fail" and check["id"] == "lark_catchup:channel-lark:record:r1"
    assert "Synthetic Group" in check["detail"] and "permission" in check["label"]

    async def settle(acks: list[dict[str, Any]]) -> list[dict[str, str]]:
        async def active(*, kinds: Any = None) -> list[dict[str, Any]]:
            return acks
        monkeypatch.setattr(attention.db_acks, "active", active)
        return await attention.settle_catchup_checks([check])

    ack = {"item_key": check["id"], "acked_at": datetime.now(timezone.utc),
           "fingerprint": {"detail": check["detail"]}}
    assert asyncio.run(settle([]))[0]["status"] == "fail"
    assert asyncio.run(settle([ack]))[0]["status"] == "ok"
    assert asyncio.run(settle([{**ack, "fingerprint": {"detail": "older text"}}]))[0]["status"] == "fail"


def test_status_schema_accepts_records_and_their_windows() -> None:
    from looper.agents import api_v1
    from looper.agents.v1_domains import status

    record = {"record_id": "r1", "pass_id": "p1", "chat_id": CHAT, "chat_name": "Synthetic Group", "message_count": None,
              "oldest": 1.0, "newest": 2.0, "reason": "boundary_expired", "detail": "boundary_expired",
              "window_keys": ["|||"], "recorded_at": 3.0, "notified_at": None}
    window = {"chat_id": "", "start": 1.0, "end": 2.0, "state": "dropped", "attempts": 0,
              "reason": "boundary_expired", "recorded_at": 3.0, "record_id": "r1"}
    channel = {"channel_id": "channel-lark", "channel_type": "lark", "channel": "lark", "healthy": True,
               "catchup": {"pending": 0, "dropped": 1, "windows": [window], "unhandled": [record]}}
    schema = status._CHANNELS["additionalProperties"]
    api_v1.validate_arguments(schema, channel)
    with pytest.raises(Exception):
        api_v1.validate_arguments(schema, {**channel, "catchup": {**channel["catchup"], "unhandled": [{**record, "reason": "other"}]}})


def test_discovery_unhandled_record_labels_chat_discovery_not_unknown_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents.channels.registry import ChannelRegistry

    records = [
        {"record_id": "r-disc", "chat_id": "", "chat_name": "", "message_count": None,
         "oldest": 100.0, "newest": 200.0, "reason": "boundary_expired", "detail": "boundary_expired"},
        {"record_id": "r-large", "chat_id": "", "chat_name": "", "message_count": None,
         "oldest": 100.0, "newest": 200.0, "reason": "failure", "detail": "too_large"},
    ]
    registry = ChannelRegistry(MessageBus(runtime_root=tmp_path))
    monkeypatch.setattr(registry, "list_channels", lambda: [
        {"channel_id": "channel-lark", "catchup": {"windows": [], "unhandled": records}}])
    by_id = {check["id"]: check for check in registry.catchup_checks()}
    assert by_id["lark_catchup:channel-lark:record:r-disc"]["detail"].startswith("Chat discovery:")
    assert "Unknown chat" not in by_id["lark_catchup:channel-lark:record:r-disc"]["detail"]
    assert by_id["lark_catchup:channel-lark:record:r-large"]["detail"].startswith("Unknown chat:")
