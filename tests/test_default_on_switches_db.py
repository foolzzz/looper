"""The six switches that ship on by default (stable context, turn context, research order, delivery guard, ledger,
Manager metrics): no stored row takes the shipped default (on), an explicit stored value always wins, a setup that is
missing what the switch needs stays quiet, and an explicit ``false`` is byte-identical to the old default (off)."""

from __future__ import annotations

import logging

import pytest

from looper.agents import api_v1, attention, chat_settings
from looper.agents.tiers import state_view
from looper.db import ledger
from tests.db_support import DSN, explicit_proactive_switches_off, run_db
from tests.manager_surface_support import assert_main_surfaces
from tests.test_manager_persona_default_off import BASELINE, observe

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

KEYS = {
    "stable_context": "manager.stable_context",
    "turn_context": "manager.turn_context.enabled",
    "research_order": "manager.research_order",
    "delivery_guard": "manager.delivery_guard.enabled",
    "ledger": "ledger.enabled",
    "metrics": "manager.metrics.enabled",
}


async def setting(pool, key, value):
    await pool.execute("INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                       "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", key, value)


async def read(pool, name):
    """What the running code answers for one switch, read the way each one reads it (ledger and stable context from
    the table on every call, the others from the settings loaded at startup)."""
    if name == "stable_context":
        return await state_view.enabled(pool)
    if name == "ledger":
        return await ledger.enabled(db=pool)
    await chat_settings.load()
    return {"turn_context": chat_settings.turn_context_enabled, "research_order": chat_settings.research_order,
            "delivery_guard": chat_settings.delivery_guard_enabled, "metrics": chat_settings.metrics_enabled}[name]()


@pytest.mark.parametrize("name", KEYS)
@pytest.mark.parametrize(("stored", "expected"), [(None, True), ("false", False), ("true", True)])
def test_a_stored_value_wins_and_no_row_takes_the_shipped_default(monkeypatch, shipped_defaults, name, stored, expected):
    async def check(pool):
        if stored is not None:
            await setting(pool, KEYS[name], stored)
        assert await read(pool, name) is expected

    run_db(check, monkeypatch, timeout=40)


@pytest.mark.parametrize("name", KEYS)
def test_a_setup_without_channels_operator_or_messages_is_quiet(monkeypatch, shipped_defaults, caplog, name):
    """On by default, but nothing to act on: no warning or error line from reading the settings, nothing in the
    needs-you summary, and an empty ledger."""

    async def check(pool):
        caplog.set_level(logging.DEBUG)
        assert await read(pool, name) is True
        summary = await attention.collect()
        assert [section for section in summary["sections"] if section["items"]] == []
        assert await ledger.enabled(db=pool) is True
        quiet = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert quiet == [], [r.getMessage() for r in quiet]

    run_db(check, monkeypatch, timeout=40)


@pytest.mark.parametrize("stable", [False, True])
def test_explicit_off_is_byte_identical_to_the_old_default(monkeypatch, tmp_path, shipped_defaults, stable):
    """The promise to an install that switched these off: with every key stored ``false`` the Manager's sections,
    first turn, command, tools and signature are the fixed bytes of the old default (stable context stored ``true``
    only in the variant that compares against the stable baseline)."""

    async def check(pool):
        await explicit_proactive_switches_off(pool)
        for key in KEYS.values():
            await setting(pool, key, "false")
        if stable:
            await setting(pool, KEYS["stable_context"], "true")
        await chat_settings.load()
        digests, tools, system = await observe(tmp_path, monkeypatch)
        assert digests == BASELINE[stable]
        assert_main_surfaces(tools, system, tmp_path, variant="stable_context" if stable else "default")

    run_db(check, monkeypatch, timeout=60)


_IS_DEFAULT = {
    "stable_context": "enabled_is_default",
    "turn_context": "turn_context_enabled_is_default",
    "research_order": "research_order_is_default",
    "delivery_guard": "enabled_is_default",
    "ledger": "ledger_enabled_is_default",
    "metrics": "enabled_is_default",
}


async def readback(name):
    """The operator readback for one switch, the same object the v1 get operation returns."""
    if name == "stable_context":
        operation = api_v1.find("POST", "/api/v1/stable_context_settings/get")
        return await api_v1.domain_for(operation).run(None, operation, {}, api_v1.OPERATOR, {})
    if name == "turn_context":
        return chat_settings.turn_context_view()
    if name in ("research_order", "ledger"):
        return await chat_settings.settings_view()
    if name == "delivery_guard":
        return chat_settings.delivery_guard_view()
    return chat_settings.metrics_view()


@pytest.mark.parametrize("name", KEYS)
@pytest.mark.parametrize("stored", [None, "true", "false"])
def test_readback_says_whether_the_row_is_stored(monkeypatch, shipped_defaults, name, stored):
    """``<key>_is_default`` is true only when no row is stored, including a stored ``true``."""

    async def check(pool):
        if stored is not None:
            await setting(pool, KEYS[name], stored)
        await chat_settings.load()
        view = await readback(name)
        assert view[_IS_DEFAULT[name]] is (stored is None)

    run_db(check, monkeypatch, timeout=40)


@pytest.mark.parametrize("name", ["stable_context", "turn_context", "ledger", "research_order"])
def test_the_shipped_default_changes_what_the_model_sees(monkeypatch, tmp_path, shipped_defaults, name):
    """Only this key has no row (the other five are stored ``false``): the Manager's input moves off the old bytes.

    Research order is the contract section ``## Looking things up``. ``observe`` checks the system prompt apart from
    the four digests (it replaces the prompt hash), so those digests stay on the off baseline.
    """

    async def check(pool):
        await explicit_proactive_switches_off(pool)
        for other, key in KEYS.items():
            if other != name:
                await setting(pool, key, "false")
        await chat_settings.load()
        digests, tools, system = await observe(tmp_path, monkeypatch)
        if name == "ledger":
            assert any("ledger" in tool["name"] for tool in tools)
        elif name == "research_order":
            assert "## Looking things up" in system
            assert digests == BASELINE[False]
        else:
            assert digests != BASELINE[False]

    run_db(check, monkeypatch, timeout=60)


@pytest.mark.parametrize("name", ["delivery_guard", "metrics"])
def test_switches_without_model_visible_text_leave_the_manager_input_unchanged(monkeypatch, tmp_path,
                                                                               shipped_defaults, name):
    async def check(pool):
        await explicit_proactive_switches_off(pool)
        for other, key in KEYS.items():
            if other != name:
                await setting(pool, key, "false")
        await chat_settings.load()
        digests, tools, system = await observe(tmp_path, monkeypatch)
        assert digests == BASELINE[False]
        assert_main_surfaces(tools, system, tmp_path, variant="default")

    run_db(check, monkeypatch, timeout=60)


@pytest.mark.parametrize("name", KEYS)
def test_an_explicit_false_row_is_not_rewritten_when_the_default_is_on(monkeypatch, shipped_defaults, name):
    """An upgrade leaves a stored ``false`` as the string ``false``. ``load`` does not rewrite the row, and the
    reader stays off."""

    async def check(pool):
        await setting(pool, KEYS[name], "false")
        await chat_settings.load()
        assert await pool.fetchval("SELECT value FROM system_settings WHERE key = $1", KEYS[name]) == "false"
        assert await read(pool, name) is False

    run_db(check, monkeypatch, timeout=40)


# Null deletes the row. The confirmation must name the shipped default (on), and must not describe the feature as
# unwired. ``also`` is an extra phrase the corrected confirmation has to carry.
NULL_RESTORE = (
    ("/api/v1/stable_context_settings/update", {"enabled": None},
     "manager.stable_context to true (built-in default)", None),
    ("/api/v1/turn_context_settings/update", {"turn_context_enabled": None},
     "manager.turn_context.enabled to true (built-in default)", "still refuses a non-operator"),
    ("/api/v1/chat_settings/update", {"research_order": None},
     "manager.research_order to true (built-in default)", None),
    ("/api/v1/delivery_guard/update", {"enabled": None},
     "manager.delivery_guard.enabled to true (built-in default)", "at most twice"),
    ("/api/v1/chat_settings/update", {"ledger_enabled": None},
     "ledger.enabled to true (built-in default)", None),
    ("/api/v1/manager_metrics_settings/update", {"enabled": None},
     "manager.metrics.enabled to true (built-in default)", None),
)


@pytest.mark.parametrize(("path", "body", "expected", "also"), NULL_RESTORE, ids=(
    "stable_context", "turn_context", "research_order", "delivery_guard", "ledger", "metrics"))
def test_a_null_restore_names_the_shipped_default(monkeypatch, shipped_defaults, path, body, expected, also):
    async def check(pool):
        operation = api_v1.find("POST", path)
        assert operation is not None
        impact = await api_v1.domain_for(operation).impact(None, operation, body, api_v1.OPERATOR, {})
        assert expected in impact
        if also is not None:
            assert also in impact
        assert "awaiting Manager integration" not in impact
        assert "wiring is separate" not in impact
        assert "replies are unchanged" not in impact

    run_db(check, monkeypatch, timeout=40)
