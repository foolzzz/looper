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
    "advisor": _FABLE, "leads_check": _HAIKU, "memory_retro": _OPUS,
}
_RETRO = "memory_retro requires an explicit profile in Settings → Roles"
_ZERO = {"project": 0, "task": 0, "schedule": 0, "manager": 0, "conversation": 0}


def _shown(profile: dict) -> tuple:
    return (profile["name"], profile["runtime"], profile["model"], profile["effort"])


def test_with_no_setting_rows_each_use_is_todays_builtin_profile(monkeypatch) -> None:
    async def check(pool) -> None:
        body = await list_uses()
        assert validate_arguments(OPERATIONS[0].result, body) == body
        assert [row["id"] for row in body["uses"]] == [use.id for use in REGISTRY]
        by_id = {row["id"]: row for row in body["uses"]}
        for use in REGISTRY:
            row = by_id[use.id]
            settings = await load_agent_settings(
                use.role, manager_session=False, manager_id="manager", wait=False)
            assert row["profile"] is not None
            assert _shown(row["profile"]) == _PINNED[use.id]
            assert _shown(row["profile"]) == (
                settings.profile.name, settings.profile.runtime.name, settings.profile.model,
                settings.profile.effort)
            assert row["layer"] == "builtin"
            assert row["overrides"] == _ZERO
            if use.id == "memory_retro":
                assert row["no_default"] is True
                assert row["runnable"] is False
                assert row["problem"] == settings.profile_error == _RETRO
            else:
                assert row["no_default"] is False
                assert row["runnable"] is (settings.profile_error is None and settings.error is None)
                assert row["problem"] == (settings.profile_error or settings.error)
            assert all(item["compatible"] is (not item["reasons"]) for item in row["compatible_profiles"])
        opus = next(item for item in by_id["manager"]["compatible_profiles"]
                    if item["name"] == "claude-code/opus")
        assert opus["compatible"] is True and opus["reasons"] == []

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
