from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents.channels import answer_delivery, down_alerts
from looper.agents.channels.base import ChannelAdapter, DeliveryReceipt, PostOutcome
from looper.agents.channels.outbound import ErrorClass
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType


class _DummyAdapter(ChannelAdapter):
    @property
    def channel_type(self) -> str:
        return "lark"

    @property
    def channel_id(self) -> str:
        return "channel-lark"

    async def start(self, bus) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def deliver(self, envelope: MessageEnvelope) -> DeliveryReceipt:
        return DeliveryReceipt(self.channel_id, True)

    def healthcheck(self) -> dict[str, object]:
        return {"healthy": True}


def _reply_envelope(*, answer_delivery_state: dict | None = None) -> MessageEnvelope:
    metadata = {"answer_delivery": answer_delivery_state} if answer_delivery_state is not None else {}
    return MessageEnvelope(
        message_id="msg-1",
        correlation_id="corr-1",
        timestamp=datetime(2026, 12, 16, 3, 21, 53, tzinfo=timezone.utc),
        source=AgentAddress(agent_type="manager", agent_id="manager"),
        target=AgentAddress(agent_type="channel", agent_id="channel-lark", channel="lark"),
        message_type=MessageType.AGENT_REPLY,
        payload={"text": "hello"},
        metadata=metadata,
    )


def test_record_envelope_delivery_ignores_pending_and_unattempted_replays() -> None:
    observed: list[bool] = []
    adapter = _DummyAdapter()
    adapter.delivery_observer = observed.append
    envelope = _reply_envelope()

    adapter.record_envelope_delivery(envelope, DeliveryReceipt("channel-lark", False, pending=True))
    adapter.record_envelope_delivery(envelope, DeliveryReceipt("channel-lark", False, attempted=False))
    assert observed == []

    adapter.record_envelope_delivery(envelope, DeliveryReceipt("channel-lark", False, attempted=True))
    adapter.record_envelope_delivery(envelope, DeliveryReceipt("channel-lark", True, attempted=True))
    assert observed == [False, True]


def test_outbox_answer_replay_returns_unattempted_and_triggers_no_down_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        bus = SimpleNamespace(checkpoint_answer=AsyncMock())
        send = AsyncMock(return_value=DeliveryReceipt("channel-lark", True))
        envelope = _reply_envelope(answer_delivery_state={
            "outbox": True,
            "outbox_failure": {"error": "transport timeout", "outcome": "unknown"},
        })

        receipt = await answer_delivery.outbox_answer(bus, envelope, "channel-lark", send)
        assert receipt.success is False
        assert receipt.outcome is PostOutcome.UNKNOWN
        assert receipt.attempted is False
        send.assert_not_awaited()

        deliveries: list[tuple[datetime, bool]] = []
        now = datetime(2026, 12, 16, 3, 35, 0, tzinfo=timezone.utc)
        adapter = _DummyAdapter()
        adapter.delivery_observer = lambda ok: deliveries.append((now, ok))
        adapter.record_envelope_delivery(envelope, receipt)
        assert deliveries == []

        class _Registry:
            down_checks: list[dict[str, str]] = []

            def delivery_events(self, channel_id: str) -> list[tuple[datetime, bool]]:
                return list(deliveries)

            def acknowledge_deliveries(self, channel_id: str, count: int) -> None:
                del deliveries[:count]

            def get(self, channel_id: str) -> _DummyAdapter:
                return adapter

            def start_state(self, channel_id: str) -> dict[str, str]:
                return {"state": "running"}

        registry = _Registry()
        monkeypatch.setattr(
            down_alerts.channel_configs,
            "list_configs",
            AsyncMock(return_value=[{"channel_id": "channel-lark", "channel_type": "lark", "enabled": True, "config": {}}]),
        )
        monkeypatch.setattr(down_alerts.system_settings, "get_settings", AsyncMock(return_value={}))
        monkeypatch.setattr(down_alerts.system_settings, "put_settings", AsyncMock())
        monkeypatch.setattr(
            down_alerts.schedules,
            "channel_delivery_streak",
            AsyncMock(return_value={"success_at": now - timedelta(hours=1), "last_failed_at": None, "failed_since": None}),
        )

        monitor = down_alerts.Monitor(registry, clock=lambda: now)
        monitor._alert_queue.drain = AsyncMock()
        await monitor.tick()
        assert registry.down_checks == []

    asyncio.run(check())


def test_direct_answer_fail_marks_replayed_terminal_failure_unattempted(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        bus = SimpleNamespace(checkpoint_answer=AsyncMock())
        record_failure = AsyncMock()
        monkeypatch.setattr(answer_delivery.channel_outbox, "record_answer_failure", record_failure)

        first_env = _reply_envelope(answer_delivery_state={})
        first = answer_delivery.DirectAnswer(bus, first_env, "channel-lark", "chat-1", "hi")
        first_receipt = await first.fail(ErrorClass.UNKNOWN, "lost connection")
        assert first_receipt.success is False
        assert first_receipt.attempted is True
        assert record_failure.await_count == 1

        replayed_env = _reply_envelope(answer_delivery_state={"alert_recorded": True, "terminal": "unknown"})
        replayed = answer_delivery.DirectAnswer(bus, replayed_env, "channel-lark", "chat-1", "hi")
        replayed_receipt = await replayed.fail(ErrorClass.UNKNOWN, "lost connection")
        assert replayed_receipt.success is False
        assert replayed_receipt.attempted is False
        assert record_failure.await_count == 1

    asyncio.run(check())
