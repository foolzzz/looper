"""The chat's settings on a real PostgreSQL: off with no row, stored through the API, read back at startup.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from looper.agents import chat_settings
from looper.db import ledger
from tests.db_support import DSN
from tests.db_support import run_db
from tests.test_api_v1_chat_session_controls_db import _api

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


def test_the_stop_setting_is_stored_and_loaded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        async with _api(tmp_path, pool, None) as (call, _):
            assert await chat_settings.load() is False
            assert (await call("chat_settings.get"))[1]["result"] == {"stop_enabled": False, "completion_turns": "dm_only", "completion_turns_is_default": True, "research_order": False, "research_order_is_default": True, "ledger_enabled": False, "ledger_enabled_is_default": True}
            assert (await call("chat_settings.update", {"stop_enabled": True}))[1]["result"] == {
                "stop_enabled": True, "completion_turns": "dm_only", "completion_turns_is_default": True, "research_order": False, "research_order_is_default": True, "ledger_enabled": False, "ledger_enabled_is_default": True}
            chat_settings.set_stop_enabled(False)  # a restart
            assert await chat_settings.load() is True
            assert (await call("chat_settings.update", {"stop_enabled": None}))[1]["result"] == {
                "stop_enabled": False, "completion_turns": "dm_only", "completion_turns_is_default": True, "research_order": False, "research_order_is_default": True, "ledger_enabled": False, "ledger_enabled_is_default": True}
            assert await chat_settings.load() is False

    run_db(test, monkeypatch, timeout=30)


def test_the_completion_turns_setting_is_stored_alone_and_loaded(monkeypatch: pytest.MonkeyPatch,
                                                                tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        async with _api(tmp_path, pool, None) as (call, _):
            await chat_settings.load()
            assert chat_settings.completion_turns() is chat_settings.CompletionTurns.DM_ONLY  # no row: the default
            assert not chat_settings.completion_turns_for_schedules()  # the default does not cover scheduled runs
            await call("chat_settings.update", {"stop_enabled": True})
            status, answer = await call("chat_settings.update", {"completion_turns": "dm_only", "research_order": False, "ledger_enabled": False})
            assert status == 200 and answer["result"] == {"stop_enabled": True, "completion_turns": "dm_only", "completion_turns_is_default": False, "research_order": False, "research_order_is_default": False, "ledger_enabled": False, "ledger_enabled_is_default": False}
            chat_settings.set_completion_turns(chat_settings.CompletionTurns.OFF)  # a restart
            await chat_settings.load()
            assert chat_settings.completion_turns() is chat_settings.CompletionTurns.DM_ONLY
            assert chat_settings.completion_turns_for_schedules()  # a stored dm_only keeps covering them
            status, answer = await call("chat_settings.update", {"completion_turns": "off"})
            assert status == 200 and answer["result"]["completion_turns"] == "off"
            assert answer["result"]["completion_turns_is_default"] is False
            chat_settings.set_completion_turns(chat_settings.CompletionTurns.DM_ONLY)  # a restart: an explicit off stays off
            await chat_settings.load()
            assert chat_settings.completion_turns() is chat_settings.CompletionTurns.OFF
            await call("chat_settings.update", {"completion_turns": "dm_only"})
            assert chat_settings.stop_enabled() is True  # the other setting kept its value
            for bad in ({"completion_turns": "groups"}, {}):
                status, answer = await call("chat_settings.update", bad)
                assert status == 400 and answer["error"]["code"] == "invalid"
            assert chat_settings.completion_turns() is chat_settings.CompletionTurns.DM_ONLY
            status, answer = await call("chat_settings.update", {"completion_turns": None})
            assert answer["result"]["completion_turns"] == "dm_only"  # null: the built-in default
            assert answer["result"]["completion_turns_is_default"] is True  # clearing restores "default", not a stored dm_only
            assert not chat_settings.completion_turns_for_schedules()
            assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key = $1",
                                       chat_settings.COMPLETION_TURNS_KEY) == 0
            await pool.execute("INSERT INTO system_settings (key, value) VALUES ($1, 'garbage')",
                               chat_settings.COMPLETION_TURNS_KEY)
            await chat_settings.load()  # a damaged value is off, never "on by default"
            assert chat_settings.completion_turns() is chat_settings.CompletionTurns.OFF

    run_db(test, monkeypatch, timeout=30)


def test_the_research_order_setting_is_stored_alone_and_loaded(monkeypatch: pytest.MonkeyPatch,
                                                               tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        async with _api(tmp_path, pool, None) as (call, _):
            await chat_settings.load()
            assert chat_settings.research_order() is False
            status, answer = await call("chat_settings.update", {"research_order": True})
            assert status == 200 and answer["result"]["research_order"] is True
            chat_settings.set_research_order(False)  # a restart
            await chat_settings.load()
            assert chat_settings.research_order() is True and chat_settings.stop_enabled() is False
            status, answer = await call("chat_settings.update", {"research_order": "yes"})
            assert status == 400 and answer["error"]["code"] == "invalid"
            status, answer = await call("chat_settings.update", {"research_order": None})
            assert answer["result"]["research_order"] is False
            assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key = $1",
                                       chat_settings.RESEARCH_ORDER_KEY) == 0

    run_db(test, monkeypatch, timeout=30)


def test_outbound_is_operator_controlled_and_survives_restart(monkeypatch: pytest.MonkeyPatch,
                                                            tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        monkeypatch.setattr(chat_settings, "_outbound_enabled", False)
        async with _api(tmp_path, pool, None) as (call, _):
            await chat_settings.load()
            assert chat_settings.outbound_enabled() is False
            status, answer = await call("outbound_gateway.update", {"outbound_enabled": True}, client=True)
            assert status == 403 and answer["error"]["code"] == "forbidden"
            status, answer = await call("outbound_gateway.update", {"outbound_enabled": True})
            assert status == 200 and answer["result"] == {"outbound_enabled": True, **chat_settings.OUTBOUND_DEFAULTS}
            assert await pool.fetchval("SELECT value FROM system_settings WHERE key=$1",
                                       chat_settings.OUTBOUND_ENABLED_KEY) == "true"
            status, answer = await call("chat_settings.update", {"ledger_enabled": True})
            assert status == 200 and answer["result"]["ledger_enabled"] is True
            assert "outbound_enabled" not in answer["result"]
            chat_settings.set_outbound_enabled(False)
            await chat_settings.load()
            assert chat_settings.outbound_enabled() is True
            status, answer = await call("outbound_gateway.update", {"outbound_enabled": None})
            assert status == 200 and answer["result"] == {"outbound_enabled": False, **chat_settings.OUTBOUND_DEFAULTS}
            view = await chat_settings.settings_view()
            assert view["ledger_enabled"] is True and "outbound_enabled" not in view
            assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key=$1",
                                       chat_settings.OUTBOUND_ENABLED_KEY) == 0

    run_db(test, monkeypatch, timeout=30)


def test_a_client_cannot_set_ledger_enabled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``ledger_enabled`` is operator-only. The rest of the body is not applied."""

    async def test(pool: Any) -> None:
        async with _api(tmp_path, pool, None) as (call, _):
            status, answer = await call("chat_settings.update",
                                        {"ledger_enabled": True, "stop_enabled": True}, client=True)
            assert status == 403 and answer["error"]["code"] == "forbidden"
            assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key = $1",
                                       ledger.ENABLED_KEY) == 0
            assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key = $1",
                                       chat_settings.STOP_ENABLED_KEY) == 0
            status, answer = await call("chat_settings.update", {"ledger_enabled": True})
            assert status == 200 and answer["result"]["ledger_enabled"] is True
            assert await pool.fetchval("SELECT value FROM system_settings WHERE key = $1",
                                       ledger.ENABLED_KEY) == "true"

    run_db(test, monkeypatch, timeout=30)


def test_stop_enabled_ships_on_by_default_and_explicit_false_survives_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shipped_defaults: None,
) -> None:
    from looper.agents import api_v1
    from looper.agents.v1_domains import chat_controls

    async def test(pool: Any) -> None:
        async with _api(tmp_path, pool, None) as (call, _):
            assert await chat_settings.load() is True
            assert (await call("chat_settings.get"))[1]["result"]["stop_enabled"] is True
            status, answer = await call("chat_settings.update", {"stop_enabled": False})
            assert status == 200 and answer["result"]["stop_enabled"] is False
            assert await pool.fetchval("SELECT value FROM system_settings WHERE key = $1",
                                       chat_settings.STOP_ENABLED_KEY) == "false"
            chat_settings.set_stop_enabled(True)  # a restart: explicit false stays off
            assert await chat_settings.load() is False
            assert await pool.fetchval("SELECT value FROM system_settings WHERE key = $1",
                                       chat_settings.STOP_ENABLED_KEY) == "false"
            operation = api_v1.find("POST", "/api/v1/chat_settings/update")
            impact = await chat_controls.impact(None, operation, {"stop_enabled": None}, api_v1.OPERATOR, {})
            assert "Set chat.stop_enabled to true (built-in default)" in impact
            status, answer = await call("chat_settings.update", {"stop_enabled": None})
            assert status == 200 and answer["result"]["stop_enabled"] is True
            assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key = $1",
                                       chat_settings.STOP_ENABLED_KEY) == 0
            assert await chat_settings.load() is True

    run_db(test, monkeypatch, timeout=30)
