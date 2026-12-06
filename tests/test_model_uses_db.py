"""With no setting rows, model_uses.list returns the profile each use resolves to today."""

from __future__ import annotations

import json
import subprocess
import time

from looper.agents.agent_settings import load_agent_settings
from looper.agents.api_v1 import validate_arguments
from looper.agents.model_uses import REGISTRY, list_uses
from looper.agents.runtimes import adapter, coco_login, cursor_login, ttadk
from looper.agents.v1_domains.model_uses import OPERATIONS
from looper.db import agent_setting_layers
from tests.db_support import run_db

_OPUS = ("claude-code/opus", "claude-code", "opus", None)
_SONNET = ("claude-code/sonnet-5-5", "claude-code", "claude-sonnet-5-5", None)
_FABLE = ("claude-code/fable-5-2", "claude-code", "claude-fable-5-2", "high")
_HAIKU = ("claude-code/haiku-5-5", "claude-code", "claude-haiku-5-5", None)
_PINNED = {
    "manager": _OPUS, "manager.background": _OPUS, "manager.handoff": _OPUS,
    "planner": _OPUS, "worker": _OPUS, "reviewer": _OPUS, "consult": _OPUS, "gate": _OPUS,
    "processor.subscription": _OPUS, "processor.extraction": _OPUS,
    "processor.intent_recognition": _OPUS, "processor.leads_backfill": _OPUS,
    "explorer": _SONNET, "task_manager": _SONNET, "advice_check": _SONNET,
    "memory_draft": _SONNET, "outbound_check": _SONNET,
    "advisor": _FABLE, "leads_check": _HAIKU,
}
_RETRO = "memory_retro requires an explicit profile in Settings → Roles"
_ZERO = {"project": 0, "task": 0, "schedule": 0, "manager": 0, "conversation": 0}


def _shown(profile: dict) -> tuple:
    return (profile["name"], profile["runtime"], profile["model"], profile["effort"])


def test_with_no_setting_rows_each_use_is_todays_builtin_profile(monkeypatch) -> None:
    async def check(pool) -> None:
        # The domain operation adds the caller's operator flag on top of the read-only list body.
        body = {**await list_uses(), "operator": True}
        assert validate_arguments(OPERATIONS[0].result, body) == body
        assert [row["id"] for row in body["uses"]] == [use.id for use in REGISTRY]
        by_id = {row["id"]: row for row in body["uses"]}
        for use in REGISTRY:
            row = by_id[use.id]
            settings = await load_agent_settings(
                use.role, manager_session=False, manager_id="manager", wait=False)
            assert row["layer"] == "builtin"
            assert row["overrides"] == _ZERO
            assert "runnable" not in row
            if use.id == "memory_retro":
                assert row["no_default"] is True
                assert row["problem"] == settings.profile_error == _RETRO
                assert row["problem_code"] == "explicit_profile_required"
                assert row["profile"] is None
            else:
                assert row["no_default"] is False
                assert "problem_code" not in row
                assert _shown(row["profile"]) == _PINNED[use.id]
                assert _shown(row["profile"]) == (
                    settings.profile.name, settings.profile.runtime.name, settings.profile.model,
                    settings.profile.effort)
                assert row["problem"] == (settings.profile_error or settings.error)
            assert all(item["compatible"] is (not item["reasons"]) for item in row["compatible_profiles"])
        opus = next(item for item in by_id["manager"]["compatible_profiles"]
                    if item["name"] == "claude-code/opus")
        assert opus["compatible"] is True and opus["reasons"] == []

    run_db(check, monkeypatch)


def test_catalog_background_model_is_visible_in_the_list_result(monkeypatch) -> None:
    async def check(pool) -> None:
        await pool.execute(
            "UPDATE llm_models SET background_model = $1 WHERE id = "
            "(SELECT model_id FROM agent_profiles WHERE name = 'claude-code/opus')",
            "synthetic-small-model",
        )
        body = {**await list_uses(), "operator": True}
        assert validate_arguments(OPERATIONS[0].result, body) == body
        by_id = {row["id"]: row for row in body["uses"]}
        assert by_id["manager"]["profile"]["background_model"] == "synthetic-small-model"
        assert "background_model" not in by_id["advisor"]["profile"]
        assert by_id["memory_retro"]["profile"] is None

    run_db(check, monkeypatch)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def test_the_read_does_not_start_a_login_probe(monkeypatch, tmp_path) -> None:
    """Cursor, coco and a TTADK profile are listed without starting a process or returning a local path."""
    calls = []

    def refuse(*args, **kwargs):
        calls.append(args[:1])
        raise OSError("model uses list must not start a process")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setenv("HOME", str(tmp_path))
    cursor_login.forget_probe()
    coco_login.forget_probe()
    ttadk.forget_probe()

    async def check(pool) -> None:
        specs = (
            ("cursor-agent", "native", "prov-cursor-login", "manager"),
            ("coco", "native", "prov-coco-login", "planner"),
            ("codex", "ttadk", "prov-codex-login", "worker"),
        )
        for runtime, launcher, provider, role in specs:
            capabilities = [item.value for item in adapter(runtime).capabilities]
            await pool.execute(
                "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) "
                "VALUES ($1, $2, $3, $4, $5)",
                f"rt-{role}", f"{role} runtime", runtime, launcher, capabilities)
            await pool.execute(
                "INSERT INTO llm_models (id, provider_id, name, protocol) "
                "VALUES ($1, $2, $3, 'openai-responses')",
                f"model-{role}", provider, f"{role}-model")
            await pool.execute(
                "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
                "VALUES ($1, $2, $3, $4)",
                f"profile-{role}", f"{role} profile", f"rt-{role}", f"model-{role}")
            await agent_setting_layers.put_layer(
                "role", role, None, {"profile_id": f"profile-{role}"}, pool=pool)
        body = await list_uses()
        time.sleep(0.3)
        assert calls == []
        for text in _strings(body):
            assert str(tmp_path) not in text
            lowered = text.lower()
            assert ".ttadk" not in lowered
            assert "/users/" not in lowered
            assert "/home/" not in lowered
            assert "/private/" not in lowered
            assert "/var/" not in lowered
            assert "/tmp/" not in lowered
        by_id = {row["id"]: row for row in body["uses"]}
        assert by_id["manager"]["profile"]["name"] == "manager profile"
        assert by_id["planner"]["profile"]["name"] == "planner profile"
        assert by_id["worker"]["profile"]["name"] == "worker profile"
        assert "must not start a process" not in json.dumps(body)

    try:
        run_db(check, monkeypatch)
    finally:
        cursor_login.forget_probe()
        coco_login.forget_probe()
        ttadk.forget_probe()


_STORED_KEY = "stored-key-for-presence"


def test_a_missing_key_and_an_unpriced_explorer_are_problems_without_reading_the_key(monkeypatch) -> None:
    """The three launch cases: a missing key, explorer's price, and coco consult left unevaluated."""
    from looper.agents import profile_registry
    from looper.agents.agent_settings import AgentType, Launch
    from looper.agents.llmrec.gateway import unrecorded_run_problem
    from looper.db import profile_registry as db
    from looper.db import role_configs

    calls = []

    async def spy(*_args, **_kwargs):
        calls.append("get_api_key")
        raise AssertionError("model uses list read an API key")

    async def check(pool) -> None:
        missing = await profile_registry.create_provider({
            "name": "no-key", "vendor_type": "custom",
            "endpoints": [{"protocol": "anthropic-messages", "base_url": "https://example.invalid/anthropic"}],
            "api_key": None,
        })
        missing_id = missing["provider"]["provider_id"]
        priced = await profile_registry.create_model({
            "provider_id": missing_id, "name": "claude-sonnet-5-5", "protocol": "anthropic-messages",
        })
        profile = await profile_registry.create_profile({
            "name": "no-key profile", "runtime_id": "rt-claude-code", "model_id": priced["model"]["model_id"],
        })
        profile_id = profile["profile"]["profile_id"]
        for role in ("worker", "reviewer", "planner"):
            await agent_setting_layers.put_layer("role", role, None, {"profile_id": profile_id}, pool=pool)
        keyed = await profile_registry.create_provider({
            "name": "has-key", "vendor_type": "custom",
            "endpoints": [{"protocol": "anthropic-messages", "base_url": "https://example.invalid/anthropic"}],
            "api_key": _STORED_KEY,
        })
        keyed_id = keyed["provider"]["provider_id"]
        assert await db.get_api_key(keyed_id) == _STORED_KEY
        unpriced = await profile_registry.create_model({
            "provider_id": keyed_id, "name": "claude-haiku-5-5", "protocol": "anthropic-messages",
        })
        explorer = await profile_registry.create_profile({
            "name": "unpriced explorer", "runtime_id": "rt-claude-code",
            "model_id": unpriced["model"]["model_id"],
        })
        await agent_setting_layers.put_layer(
            "role", "explorer", None, {"profile_id": explorer["profile"]["profile_id"]}, pool=pool)
        await pool.execute(
            "INSERT INTO role_configs (role, display_name, enabled) VALUES ('advisor', 'advisor', false) "
            "ON CONFLICT (role) DO UPDATE SET enabled = false")
        monkeypatch.setattr(db, "get_api_key", spy)
        body = await list_uses()
        assert calls == []
        text = json.dumps(body)
        assert _STORED_KEY not in text and "runnable" not in text
        by_id = {row["id"]: row for row in body["uses"]}
        for use_id in ("worker", "reviewer", "planner", "consult"):
            assert by_id[use_id]["problem"] == "api_key_missing"
            matched = next(item for item in by_id[use_id]["compatible_profiles"] if item["name"] == "no-key profile")
            assert matched["compatible"] is False and "api_key_missing" in matched["reasons"]
        settings = await load_agent_settings(AgentType.EXPLORER, manager_session=False, manager_id="manager",
                                             wait=False, static=True)
        assert by_id["explorer"]["problem"] == unrecorded_run_problem(
            Launch(settings, role=AgentType.EXPLORER), subject="a spawned run",
            cap_clause="no spend cap can hold")
        assert "no full price" in by_id["explorer"]["problem"]
        explorer_row = next(item for item in by_id["explorer"]["compatible_profiles"]
                            if item["name"] == "unpriced explorer")
        assert explorer_row["compatible"] is False and "price_blocks_cap" in explorer_row["reasons"]
        assert by_id["advisor"]["problem"] is None
        saved = await role_configs.get_config("advisor", pool=pool)
        assert saved is not None and saved["enabled"] is False
        assert "consulted" not in (by_id["consult"]["problem"] or "")

    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        OSError("model uses list must not start a process")))
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        OSError("model uses list must not start a process")))
    run_db(check, monkeypatch)
