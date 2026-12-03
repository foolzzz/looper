"""Missing rows turn leads, intents and on-request recognition on. An explicit off stays the old off path.

A fresh install has no message source and no subscription, so the switches spend nothing and raise nothing.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import attention, extraction, intent_push, intent_recognition, leads_model, subscriptions
from looper.agents.ops import Turn
from looper.agents.ops import intents_recognize
from looper.agents.ops import leads as ops_leads
from looper.agents.ops.service import MANAGER_TOOLS, ManagerOps, Platform
from tests.db_support import DSN, explicit_message_switches_off, run_db
from tests.test_manager_tools_db import _converse

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

_KEYS = {
    "leads.enabled": leads_model.leads_enabled,
    "intents.enabled": leads_model.intents_enabled,
    "intents.on_request.enabled": leads_model.on_request_enabled,
}


def test_recognition_estimate_is_five_times_the_subscription_unit_costs() -> None:
    base = extraction.estimate(100, 1)
    assert intent_recognition.recognition_estimate(100, 1) == tuple(
        part * intent_recognition.RECOGNITION_ESTIMATE_FACTOR for part in base)
    assert intent_recognition.RECOGNITION_ESTIMATE_FACTOR == 5
    assert extraction.COST_PER_RUN_USD == (0.005, 0.008)
    assert extraction.COST_PER_EVENT_USD == 0.0002


def test_a_missing_row_is_on_and_only_an_explicit_true_stays_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check(pool) -> None:
        for reader in _KEYS.values():
            assert await reader(pool) is True
        assert await leads_model.group_read_enabled(pool) is False
        assert await leads_model.rules_enabled(pool) is False
        for key, reader in _KEYS.items():
            for value, on in (("true", True), ("false", False), ("off", False), ("yes", False)):
                await pool.execute(
                    "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", key, value)
                assert await reader(pool) is on
            await pool.execute("DELETE FROM system_settings WHERE key = $1", key)
            assert await reader(pool) is True

    run_db(check, monkeypatch)


@pytest.mark.parametrize("key", list(_KEYS))
def test_default_on_is_quiet_without_a_source_or_subscription(
    monkeypatch: pytest.MonkeyPatch, key: str, caplog: pytest.LogCaptureFixture,
) -> None:
    async def check(pool) -> None:
        assert await pool.fetchval("SELECT count(*) FROM event_sources") == 0
        assert await pool.fetchval("SELECT count(*) FROM subscriptions") == 0
        assert await pool.fetchval("SELECT value FROM system_settings WHERE key = $1", key) is None
        assert await _KEYS[key](pool) is True
        caplog.clear()
        caplog.set_level(logging.INFO)
        await intent_push.IntentPushService(SimpleNamespace()).run_once()
        summary = await attention.collect()
        section = next((item for item in summary["sections"] if item["kind"] == "intents"), None)
        assert section is not None and section["state"] == "ok"
        assert section["count"] == 0 and section["items"] == [] and section["error"] is None
        noisy = [record for record in caplog.records if record.levelno >= logging.INFO and record.name.startswith((
            "looper.agents.intent_push", "looper.agents.extraction", "looper.agents.intent_recognition",
            "looper.agents.attention"))]
        assert noisy == []
        assert await pool.fetchval("SELECT count(*) FROM intent_recognitions") == 0
        assert await pool.fetchval("SELECT count(*) FROM schedule_runs") == 0
        if key != "intents.on_request.enabled":
            monkeypatch.setattr(subscriptions, "config_version", AsyncMock(return_value="v"))
            kind = "leads" if key == "leads.enabled" else "intents"
            planned = await extraction.plan(pool, {
                "id": "s", "project_id": "p", "cron": "0 * * * *", "timezone": "UTC",
                "subscription": {"output_kind": kind, "target_confirmed_at": None, "source_id": "missing",
                                 "cursor_seq": 0, "include_chats": [], "exclude_chats": []},
            }, now=datetime.now(timezone.utc), own_apps=())
            assert planned == {"skip_reason": extraction.NOT_CONFIRMED}
            assert await pool.fetchval("SELECT count(*) FROM schedule_runs") == 0

    run_db(check, monkeypatch, timeout=30)


def test_explicit_off_matches_the_old_manager_and_a_missing_row_adds_both_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    async def check(pool) -> None:
        from looper.agents.tiers.manager import ManagerAgent

        prepared: list = []
        prepare = ManagerAgent._prepare_turn

        async def keep(self, *args, **kwargs):
            result = await prepare(self, *args, **kwargs)
            if result.signature is not None:
                prepared.append(result)
            return result

        monkeypatch.setattr(ManagerAgent, "_prepare_turn", keep)
        await explicit_message_switches_off(pool)
        off = await _converse(tmp_path / "off", [[("looper_overview", {})]], ["hi"])
        workflows = any(tool.name == "looper_task_create" and "workflow" in tool.schema.get("properties", {})
                        for tool in MANAGER_TOOLS)
        assert off.tools == [tool.name for tool in MANAGER_TOOLS]
        assert prepared[0].system_prompt.layers["contract"]["name"] == "TOOLS_CONTRACT"
        assert len(prepared[0].signature) == 6 + workflows
        await pool.execute("DELETE FROM system_settings WHERE key = ANY($1::text[])", list(_KEYS))
        on = await _converse(tmp_path / "on", [[("looper_overview", {})]], ["hi"])
        assert ops_leads.LEADS_TOOL in on.tools and intents_recognize.TOOL_NAME in on.tools
        assert prepared[1].system_prompt.layers["contract"]["name"] == (
            "TOOLS_CONTRACT+LEADS_CONTRACT+INTENTS_RECOGNIZE_CONTRACT")
        assert len(prepared[1].signature) == 7

    run_db(check, monkeypatch, timeout=60)


def test_explicit_off_hides_on_request_recognition(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check(pool) -> None:
        await explicit_message_switches_off(pool)
        ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:9/", token="tok")
        listing = await ops.current_listing(Turn(channel="web", chat="c", message_id="m"))
        assert [tool["name"] for tool in listing] == [tool.name for tool in MANAGER_TOOLS]
        assert not await intents_recognize.enabled()
        await pool.execute("DELETE FROM system_settings WHERE key = $1", leads_model.INTENTS_ON_REQUEST_KEY)
        await pool.execute("UPDATE system_settings SET value = 'true' WHERE key = $1", leads_model.INTENTS_ENABLED_KEY)
        assert await intents_recognize.enabled() is True

    run_db(check, monkeypatch)
