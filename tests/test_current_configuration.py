"""The portable format gate runs before destination access on every direct path."""

import asyncio
import json

import pytest

from looper.agents import config_transfer as transfer
from tests.db_support import DSN, run_db, v1_api


@pytest.mark.parametrize("supplied", [None, "looper-config/v5", "unknown"])
@pytest.mark.parametrize("path", ["file", "preview", "apply"])
def test_only_current_format_reaches_destination(supplied, path, tmp_path):
    data = {"format": supplied} if supplied is not None else {}
    with pytest.raises(transfer.ConfigFileError) as error:
        if path == "file":
            file = tmp_path / "config.json"
            file.write_text(json.dumps(data))
            transfer.read_file(file)
        else:
            # No connection is available: rejecting the format must precede every DB/target operation.
            asyncio.run(transfer.import_config(None, data, apply=path == "apply"))
    message = str(error.value)
    assert repr(supplied) in message and transfer.FORMAT in message and "v2.13.165" in message
    assert message.index("Import old files") < message.index("upgrade") < message.index("export v4")


@pytest.mark.parametrize("legacy", ["loopx-config/v1", "looper-config/v1", "looper-config/v2", "looper-config/v3"])
def test_valid_legacy_v1_to_v3_backups_upgrade_cleanly_to_v4(legacy, tmp_path):
    from looper.agents.profile_registry import Endpoint
    from looper.agents.runtimes import ApiProtocol

    raw = {
        "format": legacy,
        "loopx_version": "2.8.0",
        "agents": [{"name": "custom-p", "runtime": "pi", "effort": None, "agent_teams": False,
                    "model": {"provider": "acct", "name": "m1", "protocol": "openai"}}],
        "providers": [
            {"name": "acct", "vendor_type": "custom", "auth": "api_key", "oauth_runtime_type": None,
             "max_concurrency": None, "env": [], "api_key": None,
             "protocols": ["openai"], "base_url": "https://api.example.test/v1",
             "models": [{"name": "m1"}]},
            {"name": "anth", "vendor_type": "custom", "auth": "api_key", "oauth_runtime_type": None,
             "max_concurrency": None, "env": [], "api_key": None,
             "protocols": ["anthropic"], "base_url": "https://anth.example.test",
             "models": [{"name": "claude-legacy"}]},
        ],
        "settings": {"layers": [{"scope": "system", "harness_prompt": None, "profile": "custom-p",
                                 "env": [], "run_budget_usd": None, "model": "old-model", "effort": "low"}]},
        "channels": [{"channel_type": "telegram", "display_name": "TG", "enabled": False, "config": {}}],
    }
    file = tmp_path / "legacy.json"
    file.write_text(json.dumps(raw))
    upgraded = transfer.read_file(file)
    assert upgraded["format"] == transfer.FORMAT
    assert upgraded["looper_version"] == "2.8.0" and "loopx_version" not in upgraded
    assert len(upgraded["profiles"]) == 1 and "agents" not in upgraded
    assert upgraded["profiles"][0]["model"]["protocol"] == ApiProtocol.OPENAI_CHAT.value
    assert upgraded["channels"][0]["channel_id"] == "channel-telegram"
    assert upgraded["channels"][0]["manager_id"] == "manager"
    assert upgraded["providers"][0]["endpoints"] == {ApiProtocol.OPENAI_CHAT.value: {"base_url": "https://api.example.test/v1"}}
    assert upgraded["providers"][1]["endpoints"] == {ApiProtocol.ANTHROPIC_MESSAGES.value: {"base_url": "https://anth.example.test"}}
    assert "protocols" not in upgraded["providers"][0] and "base_url" not in upgraded["providers"][0]
    assert upgraded["models"][0]["provider"] == "acct" and upgraded["models"][0]["protocol"] == ApiProtocol.OPENAI_CHAT.value
    assert upgraded["models"][1]["provider"] == "anth" and upgraded["models"][1]["protocol"] == ApiProtocol.ANTHROPIC_MESSAGES.value
    assert "model" not in upgraded["settings"]["layers"][0] and "effort" not in upgraded["settings"]["layers"][0]

    # Every upgraded provider endpoint parses cleanly via Endpoint.from_entry and dry-run import adds provider/model/profile.
    for prov in upgraded["providers"]:
        for proto, cfg in prov["endpoints"].items():
            parsed = Endpoint.from_entry({"provider_id": "prov-test", "protocol": proto, **cfg})
            assert parsed.protocol.value == proto

    async def preview_registry():
        target = transfer._Target(
            runtimes={"pi": {"id": "rt-pi", "name": "pi", "type": "pi", "executable": "pi", "builtin": True, "capabilities": []}},
        )
        importer = transfer._Importer(None, target, apply=False)
        for entry in upgraded["providers"]:
            await importer.provider(entry)
        for entry in upgraded["models"]:
            await importer.model(entry)
        for entry in upgraded["profiles"]:
            await importer.profile(entry)
        by_section = {(c.section, c.key): c.action for c in importer.plan.changes}
        assert by_section[("providers", "acct")] is transfer.Action.ADDED
        assert by_section[("providers", "anth")] is transfer.Action.ADDED
        assert by_section[("models", "acct / m1 / openai-chat")] is transfer.Action.ADDED
        assert by_section[("models", "anth / claude-legacy / anthropic-messages")] is transfer.Action.ADDED
        assert by_section[("profiles", "custom-p")] is transfer.Action.ADDED
        assert not any(c.action is transfer.Action.SKIPPED for c in importer.plan.changes)

    asyncio.run(preview_registry())


def test_portable_chat_settings_roundtrip_without_secrets_or_local_paths():
    """Export/import covers timezone, reply_language, morning brief, and toggle settings cleanly."""

    class FakeConn:
        def __init__(self, rows: dict[str, str]):
            self.rows = dict(rows)

        async def fetchval(self, sql: str, *args):
            if "to_regclass" in sql:
                return True
            return None

        async def fetch(self, sql: str, *args):
            keys = args[0] if args else []
            return [{"key": k, "value": v} for k, v in self.rows.items() if k in keys]

        async def execute(self, sql: str, *args):
            if "INSERT INTO system_settings" in sql:
                self.rows[args[0]] = args[1]

    async def check():
        source = FakeConn({
            "manager.metrics.enabled": "false",
            "user.timezone": "Asia/Shanghai",
            "user.reply_language": "en",
            "morning_brief.enabled": "true",
            "morning_brief.time": "08:30",
            "morning_brief.cutoff": "11:30",
            "morning_brief.task_sections": "true",
            "attention.enabled": "true",
            "tasks.conversations.enabled": "true",
            "tasks.conversations.manager_answers": "false",
            "manager.session_routing.enabled": "true",
            "manager.sessions.max_resident": "4",
        })
        exported = await transfer.stored_chat_settings(source)
        assert exported == {
            "metrics_enabled": False,
            "timezone": "Asia/Shanghai",
            "reply_language": "en",
            "morning_brief_enabled": True,
            "morning_brief_time": "08:30",
            "morning_brief_cutoff": "11:30",
            "morning_brief_task_sections": True,
            "attention_enabled": True,
            "tasks_conversations_enabled": True,
            "tasks_conversations_manager_answers": False,
            "session_routing_enabled": True,
            "max_resident": 4,
        }
        dest = FakeConn({})
        importer = transfer._Importer(dest, transfer._Target(), apply=True)
        await importer.chat(exported)
        assert await transfer.stored_chat_settings(dest) == exported
        invalid_importer = transfer._Importer(dest, transfer._Target(), apply=True)
        await invalid_importer.chat({"unknown_key": "x", "timezone": "Not/AZone"})
        skipped = [c for c in invalid_importer.plan.changes if c.action is transfer.Action.SKIPPED]
        assert {c.key for c in skipped} == {"unknown_key", "timezone"}

    asyncio.run(check())


@pytest.mark.parametrize("field", ["agents", "loopx_version"])
def test_current_format_does_not_accept_old_top_level_aliases(field, tmp_path):
    file = tmp_path / "config.json"
    file.write_text(json.dumps({"format": transfer.FORMAT, field: [] if field == "agents" else "2.6.0"}))
    with pytest.raises(transfer.ConfigFileError, match=field):
        transfer.read_file(file)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_configuration_cannot_import_ledger_events(monkeypatch, tmp_path):
    from looper.db import ledger
    from tests import ledger_support as sup

    async def check(pool):
        item = await sup.add_own(pool, "decision", title="Keep the synthetic decision")

        async def snapshot():
            return (list(await pool.fetch("SELECT * FROM ledger_items ORDER BY id")),
                    list(await pool.fetch("SELECT * FROM ledger_events ORDER BY id")))

        before = await snapshot()
        assert len(before[0]) == len(before[1]) == 1  # positive read control
        document = {"format": transfer.FORMAT}
        async with v1_api(tmp_path, pool) as call:
            status, answer = await call("config.import_preview", {"document": document})
            assert status == 200, answer  # the same valid bundle reaches the destination
            import_id = answer["result"]["import_id"]
            status, answer = await call("config.import_cancel", {"import_id": import_id})
            assert status == 200, answer
            injections = {"ledger_items": [{"id": item["number"], "status": "done"}],
                          "ledger_events": [{"item_id": item["number"], "action": "confirm", "actor_kind": "user"}],
                          "actor_kind": "user", "actor_id": "operator", "via": "dashboard"}
            for field, value in injections.items():
                status, answer = await call("config.import_preview", {"document": {**document, field: value}})
                assert status == 400 and field in str(answer), answer
                assert await snapshot() == before
        assert (await ledger.get_item(item["number"], db=pool))["status"] == "open"

    run_db(check, monkeypatch, timeout=30)
