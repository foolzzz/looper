"""Missing rows turn leads, intents and on-request recognition on. An explicit off stays the old off path.

A fresh install has no message source and no subscription, so the switches spend nothing and raise nothing.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import attention, extraction, intent_push, intent_recognition, leads_model, subscriptions
from looper.agents.ops import Turn
from looper.agents.ops import intents_recognize
from looper.agents.ops import leads as ops_leads
from looper.agents.ops.service import MANAGER_TOOLS, ManagerOps, Platform
from tests import leads_support as sup
from tests import subscription_support as stream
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


async def _turn_input(prepared: list, tmp_path, name: str) -> tuple[Any, Any]:
    chat = await _converse(tmp_path / name, [[("looper_overview", {})]], ["hi"])
    return chat, prepared[-1]


def _watch_prepared(monkeypatch: pytest.MonkeyPatch) -> list:
    from looper.agents.tiers.manager import ManagerAgent

    prepared: list = []
    prepare = ManagerAgent._prepare_turn

    async def keep(self, *args, **kwargs):
        result = await prepare(self, *args, **kwargs)
        if result.signature is not None:
            prepared.append(result)
        return result

    monkeypatch.setattr(ManagerAgent, "_prepare_turn", keep)
    return prepared


def test_a_fresh_install_turn_is_byte_identical_to_the_default_off_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    """No message source: the missing rows (on) add neither contract nor tool, so the input is the explicit-off one."""
    async def check(pool) -> None:
        prepared = _watch_prepared(monkeypatch)
        fresh, fresh_turn = await _turn_input(prepared, tmp_path, "fresh")
        await explicit_message_switches_off(pool)
        off, off_turn = await _turn_input(prepared, tmp_path, "off")
        assert fresh.tools == off.tools == [tool.name for tool in MANAGER_TOOLS]
        assert fresh_turn.system_prompt.text == off_turn.system_prompt.text
        assert fresh_turn.system_prompt.layers["contract"]["name"] == "TOOLS_CONTRACT"
        # The command line (the prompt file's hash, the tool config) names each run's own directory; masked, it is
        # the same bytes. The signature's other parts are digests of that directory-bound environment.
        assert len(fresh_turn.signature) == len(off_turn.signature)
        masked = [re.sub(r"mcp/[0-9a-f]{64}\.json", "mcp/<config>.json",
                         repr(turn.signature[0]).replace(str(tmp_path / name), "<root>"))
                  for turn, name in ((fresh_turn, "fresh"), (off_turn, "off"))]
        assert masked[0] == masked[1]

    run_db(check, monkeypatch, timeout=60)


def test_a_message_source_adds_recognition_on_the_next_turn_and_leads_wait_for_a_lead(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    async def check(pool) -> None:
        prepared = _watch_prepared(monkeypatch)
        base, _ = await _turn_input(prepared, tmp_path, "base")
        await pool.execute("INSERT INTO event_sources (id, kind, name, ingest_mode) "
                           "VALUES ('src', 'lark_user', 'Stream', 'collect')")
        with_source, turn = await _turn_input(prepared, tmp_path, "source")
        assert with_source.tools == [*base.tools, intents_recognize.TOOL_NAME]
        assert turn.system_prompt.layers["contract"]["name"] == "TOOLS_CONTRACT+INTENTS_RECOGNIZE_CONTRACT"
        assert ops_leads.LEADS_TOOL not in with_source.tools
        await sup.lead(pool, [await stream.add(pool, "aurora", sent_at=datetime.now(timezone.utc), source_id="src")],
                       source_id="src")
        with_lead, turn = await _turn_input(prepared, tmp_path, "lead")
        assert ops_leads.LEADS_TOOL in with_lead.tools and intents_recognize.TOOL_NAME in with_lead.tools
        assert turn.system_prompt.layers["contract"]["name"] == (
            "TOOLS_CONTRACT+LEADS_CONTRACT+INTENTS_RECOGNIZE_CONTRACT")
        await pool.execute("UPDATE event_sources SET ingest_mode = 'off'")  # re-read on the next turn
        stopped, _ = await _turn_input(prepared, tmp_path, "stopped")
        assert intents_recognize.TOOL_NAME not in stopped.tools and ops_leads.LEADS_TOOL in stopped.tools

    run_db(check, monkeypatch, timeout=90)


def test_explicit_off_hides_both_even_with_a_source_and_leads(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    async def check(pool) -> None:
        prepared = _watch_prepared(monkeypatch)
        await pool.execute("INSERT INTO event_sources (id, kind, name, ingest_mode) "
                           "VALUES ('src', 'lark_user', 'Stream', 'collect')")
        await sup.lead(pool, [await stream.add(pool, "aurora", sent_at=datetime.now(timezone.utc), source_id="src")],
                       source_id="src")
        await explicit_message_switches_off(pool)
        off, turn = await _turn_input(prepared, tmp_path, "off")
        assert off.tools == [tool.name for tool in MANAGER_TOOLS]
        assert turn.system_prompt.layers["contract"]["name"] == "TOOLS_CONTRACT"

    run_db(check, monkeypatch, timeout=60)


def test_each_part_reports_its_typed_reason_and_the_settings_show_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import intents, message_parts as parts
    from looper.agents.message_parts import Part, Reason

    async def reasons(pool) -> dict:
        return {state.part: state.reason for state in await parts.states(pool)}

    async def check(pool) -> None:
        assert await reasons(pool) == {Part.RECOGNITION: Reason.NO_MESSAGE_SOURCE,
                                       Part.EXTRACTION: Reason.NO_CONFIRMED_SUBSCRIPTION,
                                       Part.LEADS: Reason.NO_MESSAGE_SOURCE}
        await pool.execute("INSERT INTO event_sources (id, kind, name, ingest_mode) "
                           "VALUES ('src', 'lark_user', 'Stream', 'off')")
        got = await reasons(pool)
        assert got[Part.RECOGNITION] is Reason.NO_MESSAGE_SOURCE and got[Part.LEADS] is Reason.NO_LEADS
        await pool.execute("UPDATE event_sources SET ingest_mode = 'collect'")
        assert (await reasons(pool))[Part.RECOGNITION] is Reason.PRESENT
        await explicit_message_switches_off(pool)
        assert set((await reasons(pool)).values()) == {Reason.SWITCH_OFF}
        await pool.execute("DELETE FROM system_settings WHERE key = ANY($1::text[])", list(_KEYS))
        shown = (await intents.settings_get(db=pool))["parts"]
        assert {item["part"]: item["reason"] for item in shown} == {
            "recognition": "present", "extraction": "no_confirmed_subscription", "leads": "no_leads"}
        assert all(item["present"] == (item["reason"] == "present") for item in shown)

    run_db(check, monkeypatch)


def test_an_unreadable_gate_counts_as_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import message_parts as parts

    async def boom(*_args, **_kwargs):
        raise RuntimeError("no database")

    monkeypatch.setattr(parts.leads_model, "leads_enabled", boom)
    monkeypatch.setattr(parts.leads_model, "intents_enabled", boom)
    for state in (asyncio.run(parts.recognition_state()), asyncio.run(parts.leads_state()),
                  asyncio.run(parts.extraction_state())):
        assert state.reason is parts.Reason.UNREADABLE and not state.present


def test_explicit_off_hides_on_request_recognition(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check(pool) -> None:
        await explicit_message_switches_off(pool)
        ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:9/", token="tok")
        listing = await ops.current_listing(Turn(channel="web", chat="c", message_id="m"))
        assert [tool["name"] for tool in listing] == [tool.name for tool in MANAGER_TOOLS]
        assert not await intents_recognize.enabled()
        await pool.execute("INSERT INTO event_sources (id, kind, name, ingest_mode) "
                           "VALUES ('src', 'lark_user', 'Stream', 'collect')")
        await pool.execute("DELETE FROM system_settings WHERE key = $1", leads_model.INTENTS_ON_REQUEST_KEY)
        await pool.execute("UPDATE system_settings SET value = 'true' WHERE key = $1", leads_model.INTENTS_ENABLED_KEY)
        assert await intents_recognize.enabled() is True

    run_db(check, monkeypatch)


def _capture_notices(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    from looper.agents import admission_notices, gate_service

    sent: list[tuple[str, str | None]] = []

    async def send(_channel, _chat, text, *, group=False, idempotency_key=None):
        sent.append((text, idempotency_key))
        return True, None

    async def target():
        return SimpleNamespace(channel_id="synthetic-channel", target=SimpleNamespace(id="synthetic-chat", group=False))

    monkeypatch.setattr(admission_notices, "_sender", send)
    monkeypatch.setattr(gate_service, "dashboard_target", target)
    return sent


@pytest.mark.parametrize("kind", ["leads", "intents"])
def test_an_upgraded_install_with_a_confirmed_subscription_and_no_switch_row_extracts_and_says_so_once(
        monkeypatch: pytest.MonkeyPatch, tmp_path, kind: str) -> None:
    from looper.agents import message_parts as parts
    from tests.test_extraction_db import cursor, extractor, fire, scenario, switch

    sent = _capture_notices(monkeypatch)

    async def check(env, poster, fake) -> None:
        sid = await extractor(env, kind)  # created and confirmed while the switch was set
        # The stored state before switches defaulted to on: a confirmed, enabled subscription and no switch row.
        await env.pool.execute("DELETE FROM system_settings WHERE key = $1", f"{kind}.enabled")
        assert (await parts.extraction_state(env.pool)).present
        await stream.add(env.pool, "please look at this", chat_id="oc_dm", kind="p2p", sent_at=stream.minutes_ago(env, 5))
        before = await cursor(env, sid)
        assert (await fire(env, sid))["status"] == "completed" and len(fake.calls) == 1
        assert await cursor(env, sid) > before
        [(text, key)] = sent
        assert "settings-put --no-enabled" in text
        assert key == f"message_default_on_notice:{kind}"
        await stream.add(env.pool, "and this too", chat_id="oc_dm", kind="p2p", sent_at=stream.minutes_ago(env, 3))
        assert (await fire(env, sid))["status"] == "completed" and len(fake.calls) == 2
        assert len(sent) == 1  # once

    scenario(check, monkeypatch, tmp_path, reply="NONE")


@pytest.mark.parametrize("kind", ["leads", "intents"])
def test_a_stored_switch_value_means_no_default_on_notice(monkeypatch: pytest.MonkeyPatch, tmp_path, kind: str) -> None:
    from tests.test_extraction_db import extractor, fire, scenario

    sent = _capture_notices(monkeypatch)

    async def check(env, poster, fake) -> None:
        sid = await extractor(env, kind)  # the switch is stored as true
        await stream.add(env.pool, "please look at this", chat_id="oc_dm", kind="p2p", sent_at=stream.minutes_ago(env, 5))
        assert (await fire(env, sid))["status"] == "completed" and len(fake.calls) == 1
        assert sent == []

    scenario(check, monkeypatch, tmp_path, reply="NONE")
