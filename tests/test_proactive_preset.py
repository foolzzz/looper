"""Tests for 1-click Digital Employee proactive governance presets and stale attention bulk-acknowledgement."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, attention, attention_acks, chat_settings, mobile_auth, proactive_delivery
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, OpError
from looper.agents.ops.clients import ClientOps
from looper.agents.v1_domains import proactive_preset
from looper.db import attention_acks as db_acks
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401
from tests.test_operator_auth import TOKEN


@pytest.fixture
def fake_settings(monkeypatch):
    stored: dict[str, str] = {}
    writes: list[dict[str, str | None]] = []

    async def read(keys, **_kwargs):
        return {key: stored[key] for key in keys if key in stored}

    async def write(values, **_kwargs):
        writes.append(dict(values))
        for key, value in values.items():
            if value is None:
                stored.pop(key, None)
            else:
                stored[key] = value

    monkeypatch.setattr(chat_settings.db_settings, "get_settings", read)
    monkeypatch.setattr(chat_settings.db_settings, "put_settings", write)
    monkeypatch.setattr(proactive_preset.db_settings, "get_settings", read)
    monkeypatch.setattr(proactive_preset.db_settings, "put_settings", write)
    monkeypatch.setattr(chat_settings, "_delivery_enabled", False)
    monkeypatch.setattr(chat_settings, "_morning_brief_enabled", False)
    monkeypatch.setattr(chat_settings, "_morning_brief_task_sections", False)
    monkeypatch.setattr(chat_settings, "_inbound_coalesce_enabled", False)
    monkeypatch.setattr(chat_settings, "_mid_turn_input_enabled", False)
    chat_settings.set_delivery_policy_overrides(quiet_start_hour=22, quiet_end_hour=8, dm_daily_cap=5)
    chat_settings.session_routing.set_routing_enabled(False)
    return stored, writes


def test_operations_registered_inside_and_denied_for_read_only_mobile():
    for path, op_id in (
        ("/api/v1/proactive_delivery/apply_preset", "proactive_delivery.apply_preset"),
        ("/api/v1/attention/acknowledge_stale", "attention.acknowledge_stale"),
    ):
        op = api_v1.find("POST", path)
        assert op is not None and op.operation_id == op_id
        assert op.operator_only is True
        assert op.risk == "write"
        assert op.level is ActionLevel.INSIDE
        assert op_id in mobile_auth._READ_ONLY_DENIED_OPS
        assert mobile_auth.is_read_only_allowed(op) is False


@pytest.mark.usefixtures("clients")
def test_agent_client_token_cannot_call_preset_or_stale_ack(tmp_path, fake_settings):
    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            for path, body in (
                ("/api/v1/proactive_delivery/apply_preset", {"preset": "digital_employee_balanced", "dry_run": True}),
                ("/api/v1/attention/acknowledge_stale", {"older_than_hours": 72, "dry_run": True}),
            ):
                status, _, answer = await _send(server, f"POST {path}", _bearer(CLIENT_TOKEN), json.dumps(body))
                assert status == 403 and answer["error"]["code"] == "forbidden", answer
            assert fake_settings[1] == []

    asyncio.run(check())


def test_apply_preset_dry_run_and_atomic_write(fake_settings):
    stored, writes = fake_settings
    op = api_v1.find("POST", "/api/v1/proactive_delivery/apply_preset")

    async def check():
        preview = await proactive_preset.run(
            None,
            op,
            {
                "preset": "digital_employee_balanced",
                "quiet_start_hour": 23,
                "quiet_end_hour": 7,
                "daily_dm_cap": 4,
                "morning_brief_enabled": True,
                "dry_run": True,
            },
            api_v1.OPERATOR,
            {},
        )
        api_v1.validate_arguments(op.result, preview)
        assert preview["applied"] is False and preview["dry_run"] is True
        assert writes == [] and stored == {}
        keys = {c["key"]: c["after"] for c in preview["changes"]}
        assert keys["delivery.enabled"] == "true"
        assert keys["delivery.quiet_start_hour"] == "23"
        assert keys["delivery.quiet_end_hour"] == "7"
        assert keys["delivery.dm_daily_cap"] == "4"
        assert keys["morning_brief.enabled"] == "true"
        assert keys["subscriptions.triage.enabled"] == "true"
        assert keys["manager.session_routing.enabled"] == "true"
        assert keys["manager.inbound_coalesce.enabled"] == "true"
        assert keys["manager.mid_turn_input.enabled"] == "true"

        applied = await proactive_preset.run(
            None,
            op,
            {
                "preset": "digital_employee_balanced",
                "quiet_start_hour": 23,
                "quiet_end_hour": 7,
                "daily_dm_cap": 4,
                "morning_brief_enabled": True,
            },
            api_v1.OPERATOR,
            {},
        )
        api_v1.validate_arguments(op.result, applied)
        assert applied["applied"] is True and applied["dry_run"] is False
        # Single atomic write to system_settings
        assert len(writes) == 1
        assert chat_settings.delivery_enabled() is True
        assert chat_settings.morning_brief_enabled() is True
        assert chat_settings.session_routing.routing_enabled() is True
        assert chat_settings.inbound_coalesce_enabled() is True
        assert chat_settings.mid_turn_input_enabled() is True

        # DeliveryPolicy reflects updated quiet hours and DM daily cap
        policy = proactive_delivery.load_policy()
        assert policy.quiet_hours is not None
        assert policy.quiet_hours.start.hour == 23 and policy.quiet_hours.end.hour == 7
        assert policy.dm_daily_cap == 4

        # quiet_only preset disables autonomous triage/routing/coalescing/mid_turn while preserving quiet hours
        quiet = await proactive_preset.run(
            None,
            op,
            {"preset": "quiet_only", "quiet_start_hour": 22, "quiet_end_hour": 8, "daily_dm_cap": 3},
            api_v1.OPERATOR,
            {},
        )
        api_v1.validate_arguments(op.result, quiet)
        assert quiet["applied"] is True
        assert stored["delivery.enabled"] == "true"
        assert stored["delivery.dm_daily_cap"] == "3"
        assert stored["subscriptions.triage.enabled"] == "false"
        assert stored["manager.session_routing.enabled"] == "false"
        assert stored["manager.inbound_coalesce.enabled"] == "false"
        assert stored["manager.mid_turn_input.enabled"] == "false"

    asyncio.run(check())


def test_apply_preset_rejects_equal_quiet_hours(fake_settings):
    op = api_v1.find("POST", "/api/v1/proactive_delivery/apply_preset")

    async def check():
        with pytest.raises(OpError) as exc:
            await proactive_preset.run(
                None,
                op,
                {"preset": "digital_employee_balanced", "quiet_start_hour": 22, "quiet_end_hour": 22},
                api_v1.OPERATOR,
                {},
            )
        assert exc.value.code is ErrorCode.INVALID
        assert fake_settings[1] == []

    asyncio.run(check())


def test_acknowledge_stale_dry_run_and_audited_bulk_ack(monkeypatch):
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    stale_time = now - timedelta(hours=100)
    fresh_time = now - timedelta(hours=12)

    sections = {
        "intents": {
            "state": "ok",
            "pending": [
                {"key": "intent:1", "title": "Old intent", "since": stale_time, "facts": {"priority": "normal"}},
                {"key": "intent:2", "title": "Fresh intent", "since": fresh_time, "facts": {"priority": "normal"}},
            ],
            "acknowledged": [],
            "truncated": False,
        },
        "deliveries": {
            "state": "ok",
            "pending": [
                {"key": "delivery:old", "title": "Old delivery gap", "since": stale_time, "facts": {"reason": "timeout"}},
            ],
            "acknowledged": [],
            "truncated": False,
        },
        "schedules": {"state": "ok", "pending": [], "acknowledged": [], "truncated": False},
        "logins": {"state": "unknown", "pending": [], "acknowledged": [], "truncated": False},
        "ledger": {"state": "off", "pending": [], "acknowledged": [], "truncated": False},
        "reminders": {"state": "ok", "pending": [], "acknowledged": [], "truncated": False},
        "vault_commits": {"state": "ok", "pending": [], "acknowledged": [], "truncated": False},
    }

    upserted: list[dict] = []

    async def fake_read(kinds, _managers):
        return {k: sections[k] for k in kinds}

    async def fake_upsert(rows, **_kwargs):
        upserted.extend(rows)

    monkeypatch.setattr(attention, "enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(attention_acks, "_read", fake_read)
    monkeypatch.setattr(db_acks, "upsert", fake_upsert)

    op = api_v1.find("POST", "/api/v1/attention/acknowledge_stale")

    async def check():
        preview = await proactive_preset.acknowledge_stale({"older_than_hours": 72, "dry_run": True}, now=now)
        api_v1.validate_arguments(op.result, preview)
        assert preview["applied"] is False and preview["dry_run"] is True
        assert preview["count"] == 2
        assert preview["by_kind"] == {"intents": 1, "deliveries": 1}
        assert {item["key"] for item in preview["acknowledged"]} == {"intent:1", "delivery:old"}
        assert preview["batch_id"] is None
        assert {s["kind"] for s in preview["skipped_sections"]} == {"logins", "ledger"}
        assert upserted == []

        applied = await proactive_preset.acknowledge_stale({"older_than_hours": 72}, operator="operator", now=now)
        api_v1.validate_arguments(op.result, applied)
        assert applied["applied"] is True and applied["dry_run"] is False
        assert applied["count"] == 2 and applied["batch_id"]
        assert len(upserted) == 2
        assert all(row["via"] == "stale_bulk_ack" for row in upserted)
        assert all(row["batch_id"] == applied["batch_id"] for row in upserted)
        assert all(row["filter"]["older_than_hours"] == 72 for row in upserted)
        assert {row["item_key"] for row in upserted} == {"intent:1", "delivery:old"}

    asyncio.run(check())


def test_acknowledge_stale_refuses_when_attention_disabled(monkeypatch):
    monkeypatch.setattr(attention, "enabled", AsyncMock(return_value=False))

    async def check():
        with pytest.raises(OpError) as exc:
            await proactive_preset.acknowledge_stale({"older_than_hours": 72})
        assert exc.value.code is ErrorCode.CONFLICT

    asyncio.run(check())


def test_acknowledge_stale_http_rejects_non_ackable_kind(tmp_path, monkeypatch):
    from looper.db import manager_actions

    monkeypatch.setattr(manager_actions, "record", AsyncMock(return_value=1))
    monkeypatch.setattr(attention, "enabled", AsyncMock(return_value=True))

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            status, _, answer = await _send(
                server,
                "POST /api/v1/attention/acknowledge_stale",
                _bearer(TOKEN),
                json.dumps({"older_than_hours": 72, "kinds": ["gates"]}),
            )
            assert status == 400 and answer["error"]["code"] == "invalid", answer

    asyncio.run(check())
