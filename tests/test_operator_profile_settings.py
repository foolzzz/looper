"""The profile note and resident switch are operator-only, with fail-closed profile reads."""

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper import loopercli
from looper.agents import api_v1, chat_settings, operator_profile, vault
from looper.agents.action_levels import ActionLevel
from looper.agents.channels import operator_ids
from looper.agents.ops import OpError
from looper.agents.ops.clients import ClientOps
from looper.agents.ops.service import MANAGER_TOOLS
from looper.agents.v1_domains import operator_profile as profile_api
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401
from tests.test_operator_auth import TOKEN

OFF = {"enabled": False, "group_turns_isolated": False, "group_isolation_reason": None}
ON = {"enabled": True, "group_turns_isolated": True, "group_isolation_reason": "profile_on",
      "missing_operator_ids": []}
HELD = {"enabled": False, "group_turns_isolated": True, "group_isolation_reason": "main_holds_profile"}


@pytest.fixture(autouse=True)
def _isolation_state(monkeypatch):
    """``update_enabled`` applies the switch to process-wide routing state: start and end each test with it off."""
    from looper.agents import session_routing

    for name in ("_routing_enabled", "_profile_isolation", "_main_holds_profile"):
        monkeypatch.setattr(session_routing, name, False)



@pytest.fixture
def store(monkeypatch):
    saved: dict[str, str] = {}
    block: dict[str, object] = {}
    writes: list[tuple] = []

    async def read(keys):
        return {key: saved[key] for key in keys if key in saved}

    async def put(values):
        writes.append(("settings", dict(values)))
        for key, value in values.items():
            if value is None:
                saved.pop(key, None)
            else:
                saved[key] = value

    async def retain_or_replace(*, text, body):
        writes.append(("retain", text))
        if block.get("text") == text and block.get("body") == body:
            return block["version"]
        version = int(block.get("version", 0)) + 1
        block.update(text=text, body=body, version=version)
        return version

    monkeypatch.setattr(operator_profile.db_settings, "get_settings", read)
    monkeypatch.setattr(operator_profile.db_settings, "put_settings", put)
    monkeypatch.setattr(operator_profile.blocks, "retain_or_replace", retain_or_replace)
    monkeypatch.setattr(vault, "_git_root", AsyncMock(return_value=None))
    # No database pool exists in this module: the enabled view's bot lookup is mocked per test.
    monkeypatch.setattr(operator_ids, "missing", AsyncMock(return_value=[]))
    return saved, block, writes


def _vault(tmp_path: Path, saved: dict) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "关于我.md").write_text("## 名字\nAda\n", encoding="utf-8")
    (root / "notes").mkdir()
    saved[vault.SETTING_KEY] = json.dumps({
        "path": str(root.resolve()), "writable": ["notes"], "rules_file": None, "manager_read": True})
    return root


def test_profile_operations_are_private_and_not_manager_tools() -> None:
    by_id = {op.operation_id: op for op in profile_api.OPERATIONS}
    assert set(by_id) == {"profile.get", "profile_source.get", "profile_source.update",
                          "profile_settings.get", "profile_settings.update"}
    for operation in by_id.values():
        assert operation.description.startswith(operation.summary)
        assert operation.operator_only and operation.tool is None and operation.level is ActionLevel.INSIDE
        if operation.operation_id.endswith("update"):
            assert operation.risk == "high" and operation.confirms
    commands = {(head, tail): item.operator_only
                for head, tail, _, _, item in loopercli.generated_operations(api_v1.document())}
    assert commands[("profile", "get")] is True
    assert commands[("profile-settings", "update")] is True
    assert not [field for field in chat_settings.FIELDS if "profile" in field]
    assert not [tool for tool in MANAGER_TOOLS if tool.name.startswith("looper_profile")]


def test_default_note_is_compiled_without_a_legacy_source_or_injection_setting(store, tmp_path) -> None:
    saved, block, writes = store

    async def check():
        assert (await operator_profile.profile_view())["configured"] is False
        assert not writes
        _vault(tmp_path, saved)
        # Legacy directory values cannot silently select another source.
        saved["manager.profile.source"] = "unrelated"
        view = await operator_profile.profile_view()
        assert view["text"] == "Name: Ada" and view["version"] == 1
        assert await operator_profile.source_view() == {"source": "关于我.md"}
        assert await operator_profile.settings_view() == OFF
        assert await operator_profile.resident_text() == view["text"]
        assert block["version"] == 1 and len(writes) == 1  # resident reads do not update the cache

    asyncio.run(check())


def test_source_alias_preserves_the_vault_and_null_restores_the_default(store, tmp_path) -> None:
    saved, _, _ = store
    root = _vault(tmp_path, saved)
    (root / "notes/profile.md").write_text("## Name\nBee\n", encoding="utf-8")

    async def check():
        assert await operator_profile.update_source("notes/profile.md") == {"source": "notes/profile.md"}
        raw = json.loads(saved[vault.SETTING_KEY])
        assert raw["writable"] == ["notes"] and raw["manager_read"] is True
        assert await operator_profile.resident_text() == "Name: Bee"
        assert await operator_profile.update_source(None) == {"source": "关于我.md"}
        assert await operator_profile.resident_text() == "Name: Ada"
        (root / "关于我.md").unlink()
        assert await operator_profile.update_source(None) == {"source": "关于我.md"}
        assert await operator_profile.resident_text() == ""
        with pytest.raises(operator_profile.ProfileError, match="relative"):
            await operator_profile.update_source(str(root / "关于我.md"))
        with pytest.raises(operator_profile.ProfileError, match="relative Markdown"):
            operator_profile.checked_update({"source": 1})
        with pytest.raises(operator_profile.ProfileError, match="relative Markdown"):
            operator_profile.checked_update({})

    asyncio.run(check())


def test_source_confirmation_is_read_only_and_switch_default_is_off(store, tmp_path) -> None:
    saved, _, writes = store
    _vault(tmp_path, saved)

    async def check():
        operation = api_v1.find("POST", "/api/v1/profile_source/update")
        text = await profile_api.impact(None, operation, {"source": None}, api_v1.OPERATOR, {})
        assert "knowledge_vault.profile_source" in text and "关于我.md" in text
        assert not writes
        assert await operator_profile.update_enabled(True) == ON
        # on, then off with no turn between: main's session is held, so group turns stay isolated until /new
        assert await operator_profile.update_enabled(False) == HELD
        await operator_profile.clear_main_holds()
        saved[operator_profile.ENABLED_KEY] = "True"
        assert await operator_profile.enabled() is False
        assert await operator_profile.update_enabled(None) == OFF
        assert operator_profile.ENABLED_KEY not in saved
        with pytest.raises(operator_profile.ProfileError, match="enabled"):
            await operator_profile.update_enabled("true")

    asyncio.run(check())


def test_the_enabled_view_lists_bots_without_an_operator_id_until_the_switch_goes_off(
        store, monkeypatch) -> None:
    bots = [operator_ids.BotRef("channel-telegram", "telegram", "Example Telegram"),
            operator_ids.BotRef("channel-lark", "lark_bot", "Example Lark bot")]
    lookup = AsyncMock(return_value=bots)
    monkeypatch.setattr(operator_ids, "missing", lookup)

    async def check():
        enabled = await operator_profile.update_enabled(True)
        assert enabled["missing_operator_ids"] == [asdict(bot) for bot in bots]
        operation = api_v1.find("POST", "/api/v1/profile_settings/get")
        # The optional field validates against the published VIEW schema, with and without bots.
        assert api_v1.validate_arguments(operation.result, enabled) == enabled
        assert api_v1.validate_arguments(operation.result, OFF) == OFF
        # A later read keeps the list while the stored switch stays on, so the dashboard notice survives a reload.
        assert (await operator_profile.settings_view())["missing_operator_ids"] == [asdict(bot) for bot in bots]
        assert lookup.await_count == 2  # the update and the read-back each look the bots up once
        off = await operator_profile.update_enabled(False)
        assert "missing_operator_ids" not in off
        assert "missing_operator_ids" not in await operator_profile.settings_view()
        # With the switch off no channel lookup happens: the off view keeps the old contract and side effects.
        assert lookup.await_count == 2

    asyncio.run(check())


def test_the_enabled_view_carries_an_empty_list_when_every_bot_has_an_operator_id(store) -> None:
    async def check():
        view = await operator_profile.update_enabled(True)
        assert view["missing_operator_ids"] == [] and view["enabled"] is True
        assert "missing_operator_ids" not in await operator_profile.update_enabled(False)

    asyncio.run(check())


@pytest.mark.parametrize("problem", ["missing", "outside", "malformed", "settings_unavailable"])
def test_read_failures_log_and_omit_the_profile_without_returning_cached_text(
    store, tmp_path, monkeypatch, caplog, problem,
) -> None:
    saved, block, writes = store
    root = _vault(tmp_path, saved)
    note = root / "关于我.md"

    async def check():
        assert (await operator_profile.profile_view())["text"] == "Name: Ada"  # positive read control
        if problem == "missing":
            note.unlink()
        elif problem == "outside":
            outside = tmp_path / "outside.md"
            outside.write_text("## 名字\nLeak\n", encoding="utf-8")
            note.unlink()
            note.symlink_to(outside)
        elif problem == "malformed":
            note.write_text("---\nsummary: unclosed", encoding="utf-8")
        else:
            monkeypatch.setattr(operator_profile.db_settings, "get_settings", AsyncMock(side_effect=OSError("offline")))
        assert await operator_profile.resident_text() == ""
        assert (await operator_profile.profile_view())["configured"] is False
        assert "omitting it" in caplog.text
        assert block["text"] == "Name: Ada" and len(writes) == 1

    asyncio.run(check())


@pytest.mark.parametrize("operation_id", [op.operation_id for op in profile_api.OPERATIONS])
@pytest.mark.usefixtures("clients")
def test_an_agent_token_cannot_read_or_change_the_profile(tmp_path, monkeypatch, store, operation_id):
    operation = next(op for op in api_v1.operations() if op.operation_id == operation_id)
    run = AsyncMock(side_effect=AssertionError("agent token reached the profile"))
    monkeypatch.setattr(api_v1.domain_for(operation), "run", run)
    body = ({"source": "关于我.md"} if operation_id == "profile_source.update" else
            {"enabled": True} if operation_id == "profile_settings.update" else {})

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            status, _, answer = await _send(server, f"POST {operation.path}", _bearer(CLIENT_TOKEN), json.dumps(body))
            assert status == 403 and answer["error"]["code"] == "forbidden"
            run.assert_not_awaited()
            assert store[2] == []

    asyncio.run(check())


@pytest.mark.usefixtures("clients")
def test_operator_v1_reads_the_profile_and_controls_injection(tmp_path, monkeypatch, store):
    from looper.db import manager_actions

    monkeypatch.setattr(manager_actions, "record", AsyncMock(return_value=1))
    _vault(tmp_path, store[0])

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())

            async def post(path, body):
                status, _, answer = await _send(server, f"POST /api/v1/{path}", _bearer(TOKEN), json.dumps(body))
                assert status == 200 and answer["status"] == "ok", answer
                return answer["result"]

            assert (await post("profile/get", {}))["text"] == "Name: Ada"
            assert await post("profile_settings/get", {}) == OFF
            assert await post("profile_settings/update", {"enabled": True}) == ON
            assert await post("profile_settings/update", {"enabled": None}) == HELD  # main still holds it until /new
            status, _, answer = await _send(server, "POST /api/v1/profile_source/update", _bearer(TOKEN),
                                            json.dumps({"source": "missing.md"}))
            assert status == 400 and answer["error"]["code"] == "invalid"

    asyncio.run(check())


def test_the_confirmation_texts_state_what_the_profile_switch_does_to_group_turns() -> None:
    async def check():
        operation = api_v1.find("POST", "/api/v1/profile_settings/update")
        on = await profile_api.impact(None, operation, {"enabled": True}, api_v1.OPERATOR, {})
        assert "no longer run in main" in on and "no longer see your direct chats" in on
        assert "every other setting" not in on and "unchanged" not in on
        assert "session search setting that is stored as enabled takes effect" in on
        # The follow-up notice: without a bot's My ID the operator's own group turns share the restricted
        # platform-tools session; runtimes that cannot run it refuse; the id lives in Settings → Channels.
        assert "restricted shared session" in on and "platform tools" in on and "My ID" in on
        assert "Settings → Channels" in on and "refused" in on
        off = await profile_api.impact(None, operation, {"enabled": False}, api_v1.OPERATOR, {})
        assert profile_api.HOLD_RULE_EN in off and profile_api.HOLD_RULE_ZH in off
        assert profile_api.HOLD_RULE_EN == ("Once the profile has been on, group turns return to main only when the "
                                            "profile is off AND main has started a new session.")

    asyncio.run(check())


@pytest.mark.parametrize("flags, expected", [
    ({"_profile_isolation": True}, "the operator profile is on"),
    ({"_main_holds_profile": True}, "main's current session still holds the operator profile"),
    ({}, None),
])
def test_switching_routing_off_does_not_say_back_to_main_while_group_turns_stay_isolated(
        monkeypatch, flags, expected) -> None:
    from looper.agents import session_routing
    from looper.agents.v1_domains import chat_controls

    for name, value in flags.items():
        monkeypatch.setattr(session_routing, name, value)

    async def check():
        operation = api_v1.find("POST", "/api/v1/session_routing/update")
        text = await chat_controls.impact(None, operation, {"session_routing_enabled": False}, api_v1.OPERATOR, {})
        assert "New messages go to the main session again" in text
        if expected is None:
            assert "Group turns do not go back to main" not in text
        else:
            assert "Group turns do not go back to main" in text and expected in text

    asyncio.run(check())


def test_the_routing_view_shows_the_isolation_and_its_reason(monkeypatch) -> None:
    from looper.agents import session_routing

    assert chat_settings.session_routing_view()["group_turns_isolated"] is False
    monkeypatch.setattr(session_routing, "_main_holds_profile", True)
    view = chat_settings.session_routing_view()
    assert view["session_routing_enabled"] is False  # not "off" by omission: the isolation says why groups stay apart
    assert view["group_turns_isolated"] is True and view["group_isolation_reason"] == "main_holds_profile"


def test_switching_the_profile_on_stores_the_held_flag_in_the_same_write(store) -> None:
    saved, _, writes = store
    held = session_routing_key()

    async def check():
        await operator_profile.update_enabled(True)
        assert writes[-1] == ("settings", {operator_profile.ENABLED_KEY: "true", held: "true"})  # one write, both rows
        assert saved[held] == "true"
        await operator_profile.update_enabled(False)  # off writes no flag and clears none
        assert saved[held] == "true" and saved[operator_profile.ENABLED_KEY] == "false"
        assert writes[-1] == ("settings", {operator_profile.ENABLED_KEY: "false"})

    asyncio.run(check())


def test_a_failed_write_fails_the_switch_on_and_changes_nothing(store, monkeypatch) -> None:
    from looper.agents import session_routing

    saved, _, _ = store

    async def failing(values):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(operator_profile.db_settings, "put_settings", failing)

    async def check():
        with pytest.raises(RuntimeError):
            await operator_profile.update_enabled(True)
        assert not saved and not session_routing.profile_isolation() and not session_routing.main_holds_profile()

    asyncio.run(check())


@pytest.mark.parametrize("stored, flagged, writes_flag", [
    ({"manager.profile.enabled": "true"}, True, True),  # upgraded with the profile on: no flag row yet
    ({"manager.profile.enabled": "true", "manager.profile.main_session_holds": "true"}, True, False),
    ({}, False, False),  # never on: nothing is marked
    ({"manager.profile.enabled": "false"}, False, False),  # off at upgrade: no backfill
    ({"manager.profile.enabled": "True"}, False, False),  # only the literal true counts
])
def test_startup_flags_main_when_the_switch_is_stored_on_without_a_flag_row(store, stored, flagged, writes_flag) -> None:
    from looper.agents import session_routing

    saved, _, writes = store
    saved.update(stored)
    session_routing.apply_stored(stored)
    before = len(writes)

    async def check():
        await operator_profile.backfill_held(stored)

    asyncio.run(check())
    assert session_routing.main_holds_profile() is flagged
    assert (len(writes) > before) is writes_flag
    assert (saved.get(session_routing.PROFILE_HELD_KEY) == "true") is flagged


def test_the_startup_flag_holds_in_memory_when_it_cannot_be_stored(store, monkeypatch) -> None:
    from looper.agents import session_routing

    async def failing(values):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(operator_profile.db_settings, "put_settings", failing)
    asyncio.run(operator_profile.backfill_held({"manager.profile.enabled": "true"}))
    assert session_routing.main_holds_profile()  # the safe direction


def test_a_main_turn_stores_a_flag_row_that_only_memory_had(store, monkeypatch, caplog) -> None:
    from looper.agents import session_routing

    saved, _, writes = store
    session_routing.set_main_holds_profile(True)  # a failed startup backfill left it in memory only
    key = session_routing.PROFILE_HELD_KEY

    async def failing(values):
        raise RuntimeError("database unavailable")

    real_put = operator_profile.db_settings.put_settings
    monkeypatch.setattr(operator_profile.db_settings, "put_settings", failing)
    with caplog.at_level("WARNING"):
        asyncio.run(operator_profile.mark_main_holds())
        asyncio.run(operator_profile.mark_main_holds())
    assert session_routing.main_holds_profile() and key not in saved  # memory stays true; the failure does not stop the turn
    assert sum("kept in memory" in r.message for r in caplog.records) == 1  # logged once, not per turn
    monkeypatch.setattr(operator_profile.db_settings, "put_settings", real_put)
    asyncio.run(operator_profile.mark_main_holds())
    assert saved[key] == "true"
    before = len(writes)
    asyncio.run(operator_profile.mark_main_holds())
    assert len(writes) == before  # the row exists: no write per turn


def test_a_reload_keeps_a_flag_that_only_memory_had_until_main_starts_a_new_session(store) -> None:
    from looper.agents import session_routing

    saved, _, _ = store
    session_routing.set_main_holds_profile(True)
    session_routing.apply_stored({})  # profile off, no row: a settings save, an import or a restart
    assert session_routing.main_holds_profile()
    assert session_routing.isolation_reason("manager") is session_routing.IsolationReason.MAIN_HOLDS_PROFILE
    asyncio.run(operator_profile.mark_main_holds())
    assert saved[session_routing.PROFILE_HELD_KEY] == "true"
    session_routing.apply_stored(dict(saved))
    assert session_routing.main_holds_profile()
    asyncio.run(operator_profile.clear_main_holds())  # /new clears memory and row together
    session_routing.apply_stored(dict(saved))
    assert not session_routing.main_holds_profile() and session_routing.PROFILE_HELD_KEY not in saved


def test_with_the_profile_off_and_no_flag_the_status_is_plain_routing_state(monkeypatch) -> None:
    from looper.agents import session_routing

    monkeypatch.setattr(session_routing, "_max_resident", 4)
    view = chat_settings.session_routing_view()
    assert view == {"session_routing_enabled": False, "max_resident": 4, "group_turns_isolated": False,
                    "group_isolation_reason": None}  # nothing affirmative about the profile
    assert session_routing.isolation_reason("manager") is None
    from looper.agents.v1_domains import chat_controls

    assert chat_controls._isolation_tail() == ""


def test_the_session_search_refusal_names_both_causes() -> None:
    from looper.agents.ops import session_search

    text = session_search.NOT_ISOLATED
    assert "session routing is off" in text and "operator profile gives no group isolation" in text


def session_routing_key() -> str:
    from looper.agents import session_routing

    return session_routing.PROFILE_HELD_KEY


def test_turning_the_profile_on_warns_about_a_runtime_without_platform_tools(store, monkeypatch) -> None:
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from looper.agents import agent_settings, api_v1
    from looper.agents.agent_settings import AgentType, resolve
    from looper.agents.profile_registry import LegacyAgentProfile, LegacyProviderSpec, RuntimeSpec
    from looper.agents.runtimes import ADAPTERS, AuthKind
    from looper.agents.v1_domains import operator_profile as profile_api

    def legacy_profile(runtime_type: str) -> LegacyAgentProfile:
        adapter = ADAPTERS[runtime_type]
        runtime = RuntimeSpec(f"rt-{runtime_type}", runtime_type, runtime_type, "", adapter.capabilities)
        provider = LegacyProviderSpec("prov", "prov", AuthKind.API_KEY, adapter.protocols)
        return LegacyAgentProfile("p", f"{runtime_type}/m", runtime, provider, "m")

    def settings_for(runtime_type: str):
        return replace(resolve(AgentType.MANAGER, {}), profile=legacy_profile(runtime_type))

    async def check():
        # The manager's runtime lacks the platform-tools mode: the switch still saves, with a typed warning.
        monkeypatch.setattr(agent_settings, "load_agent_settings",
                            AsyncMock(return_value=settings_for("codex")))
        view = await operator_profile.update_enabled(True)
        assert view["enabled"] is True and view["group_isolation_reason"] == "profile_on"
        assert view["warnings"] == [{
            "reason": "restricted_sessions_unsupported",
            "message": view["warnings"][0]["message"], "fixes": view["warnings"][0]["fixes"]}]
        assert view["warnings"][0]["fixes"] and all(view["warnings"][0]["fixes"])
        assert api_v1.validate_arguments(profile_api.VIEW, view) == view
        # The explicit switch value was stored and applied: the warning never refuses.
        assert store[0][operator_profile.ENABLED_KEY] == "true"
        # Turning it off never warns, even though main's held flag keeps group turns isolated until /new.
        off = await operator_profile.update_enabled(False)
        assert "warnings" not in off and off["group_isolation_reason"] == "main_holds_profile"
        # A runtime that declares the mode: the same save carries no warning.
        monkeypatch.setattr(agent_settings, "load_agent_settings",
                            AsyncMock(return_value=settings_for("claude-code")))
        clean = await operator_profile.update_enabled(True)
        assert "warnings" not in clean and api_v1.validate_arguments(profile_api.VIEW, clean) == clean

    asyncio.run(check())
