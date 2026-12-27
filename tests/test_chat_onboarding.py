"""Unit and contract tests for Track C: Chat-as-Config Onboarding & Inline Visuals backend."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import bot_memory_guardrails as guardrails, chat_onboarding, mobile_auth, model_call
from looper.agents.v1_domains import chat_onboarding as chat_onboarding_domain


def test_derive_bot_name_and_key():
    assert chat_onboarding.derive_bot_name("负责每周发版验收与风险巡检。", None) == "负责每周发版验收与风险巡检"
    assert chat_onboarding.derive_bot_name("anything", "Release Bot") == "Release Bot"

    key = chat_onboarding.derive_bot_key("Release Bot", "Handle weekly releases")
    assert key == "release-bot-handle-weekl" or key.startswith("release-bot")
    assert key[0].isalpha()

    zh_key = chat_onboarding.derive_bot_key("发版助手", "负责灰度发布")
    assert zh_key.startswith("bot-")
    assert len(zh_key) == 12


def test_detect_setup_gap_deterministic_and_dismissible():
    cards = chat_onboarding.detect_setup_gap(
        "manager-ops",
        has_channel_binding=False,
        has_project_binding=False,
        vault_read_enabled=False,
        missing_skills=["github", "sentry"],
    )
    kinds = [c["kind"] for c in cards]
    assert kinds == ["connect_channel", "bind_project", "enable_vault_read", "install_skill"]
    for card in cards:
        assert card["card_id"].startswith("sc_")
        assert len(card["card_id"]) == 15
        assert card["title_zh"] and card["title_en"]
        assert card["summary_zh"] and card["summary_en"]
        assert card["action"]["type"] in ("inline_api", "navigate")
        assert card["action"]["target_hash"].startswith("#")

    # Dismissing the first two cards removes them deterministically.
    dismissed = [cards[0]["card_id"], cards[1]["card_id"]]
    remaining = chat_onboarding.detect_setup_gap(
        "manager-ops",
        has_channel_binding=False,
        has_project_binding=False,
        vault_read_enabled=False,
        missing_skills=["github", "sentry"],
        dismissed_card_ids=dismissed,
    )
    assert [c["kind"] for c in remaining] == ["enable_vault_read", "install_skill"]


def test_build_soul_diff():
    diff = chat_onboarding.build_soul_diff("Line 1\nOld line", "Line 1\nNew line")
    assert "-Old line" in diff
    assert "+New line" in diff
    assert "SOUL.md (draft)" in diff


def test_mobile_read_only_denies_all_onboarding_writes():
    ops = {op.operation_id: op for op in chat_onboarding_domain.OPERATIONS}
    assert mobile_auth.is_read_only_allowed(ops["onboarding.settings_get"]) is True
    assert mobile_auth.is_read_only_allowed(ops["onboarding.state_get"]) is True
    for write_op in (
        "onboarding.settings_update",
        "onboarding.quick_create_bot",
        "onboarding.generate_soul_draft",
        "onboarding.apply_soul_draft",
        "onboarding.dismiss_soul_draft",
        "onboarding.dismiss_setup_card",
    ):
        assert mobile_auth.is_read_only_allowed(ops[write_op]) is False


def test_feature_flags_default_off(monkeypatch):
    store: dict[str, str] = {}

    async def fake_get(keys, pool=None):
        return {k: store[k] for k in keys if k in store}

    async def fake_put(values, pool=None):
        store.update(values)

    monkeypatch.setattr(chat_onboarding.db_system_settings, "get_settings", fake_get)
    monkeypatch.setattr(chat_onboarding.db_system_settings, "put_settings", fake_put)

    flags = asyncio.run(chat_onboarding.get_feature_flags())
    assert flags == {"inline_visuals_enabled": False, "chat_onboarding_enabled": False}

    updated = asyncio.run(chat_onboarding.update_feature_flags(inline_visuals_enabled=True))
    assert updated == {"inline_visuals_enabled": True, "chat_onboarding_enabled": False}


def test_quick_create_bot_safe_defaults_and_secret_rejection(monkeypatch):
    store: dict[str, str] = {}
    captured_payload: dict[str, object] = {}

    async def fake_key_used(manager_id, pool=None):
        return False

    async def fake_create_manager(payload):
        captured_payload.update(payload)
        return {"manager": {"id": f"manager-{payload['key']}", "name": payload["name"]}}

    async def fake_update_setting(key, mutator, pool=None):
        store[key] = mutator(store.get(key))

    async def fake_get(keys, pool=None):
        return {k: store[k] for k in keys if k in store}

    monkeypatch.setattr(chat_onboarding.db_managers, "key_used", fake_key_used)
    monkeypatch.setattr(chat_onboarding.managers_api, "create_manager", fake_create_manager)
    monkeypatch.setattr(chat_onboarding.db_system_settings, "update_setting", fake_update_setting)
    monkeypatch.setattr(chat_onboarding.db_system_settings, "get_settings", fake_get)

    # Secret in goal is rejected fail-closed.
    with pytest.raises(guardrails.BotMemoryGuardrailError):
        asyncio.run(chat_onboarding.quick_create_bot(goal="Use token ghp_1234567890abcdef1234567890abcdef1234"))

    res = asyncio.run(chat_onboarding.quick_create_bot(goal="Track release checklists and verify PR gates", name="Release Helper"))
    assert res["onboarding_state"] == "awaiting_first_task"
    assert res["work_hash"] == f"#work/manager/{res['manager']['id']}"
    assert captured_payload["tools"] == "tasks"
    assert captured_payload["task_scope"] == "own"
    assert captured_payload["routing_mode"] == "explicit_only"

    state = asyncio.run(chat_onboarding.get_bot_state(res["manager"]["id"]))
    assert state["state"] == "awaiting_first_task"
    assert state["goal"] == "Track release checklists and verify PR gates"


def test_generate_soul_draft_uses_memory_draft_and_blocks_secrets(monkeypatch, tmp_path: Path):
    store: dict[str, str] = {}

    async def fake_get_manager(bot_id, pool=None):
        return {"id": bot_id, "name": "Ops Bot", "description": "Monitor alerts", "system_prompt": "Old prompt"}

    async def fake_get_memory(bot_id, doc_key, pool=None):
        return None

    async def fake_get_settings(keys, pool=None):
        return {k: store[k] for k in keys if k in store}

    async def fake_update_setting(key, mutator, pool=None):
        store[key] = mutator(store.get(key))

    monkeypatch.setattr(chat_onboarding.db_managers, "get_manager", fake_get_manager)
    monkeypatch.setattr(chat_onboarding.db_bot_memories, "get_memory", fake_get_memory)
    monkeypatch.setattr(chat_onboarding.db_system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(chat_onboarding.db_system_settings, "update_setting", fake_update_setting)

    fake_settings = SimpleNamespace(
        error=None,
        profile_error=None,
        profile=SimpleNamespace(custom_prompt=""),
    )

    seen_calls: list[model_call.ChildCall] = []

    async def fake_call(request, *, parse, backend=None):
        seen_calls.append(request)
        raw = json.dumps({
            "mission": "Monitor service alerts and draft triage reports.",
            "boundaries": ["Never restart production services automatically."],
            "communication_style": "Concise bullet summary.",
            "protected_rule": "- [protected] Always require operator confirmation before production changes.",
        })
        return model_call.CallOk(
            value=parse(raw),
            execution=model_call.Execution(None, cost_usd=0.002),
        )

    monkeypatch.setattr(chat_onboarding.model_call, "call", fake_call)

    res = asyncio.run(
        chat_onboarding.generate_soul_draft(
            "manager-ops",
            runtime_root=tmp_path,
            task_summary="Completed first alert triage for API latency spike.",
            agent_settings=fake_settings,  # type: ignore[arg-type]
            role_config={"enabled": True, "timeout_seconds": 60},
        )
    )

    assert res["generated"] is True
    assert res["onboarding_state"] == "draft_ready"
    assert res["soul_draft"]["draft_id"].startswith("sd_")
    assert "[protected]" in res["soul_draft"]["proposed_soul"]
    assert "+# SOUL — Ops Bot" in res["soul_draft"]["diff_preview"]
    assert len(seen_calls) == 1
    assert seen_calls[0].child.use_id == "memory_draft"
    assert seen_calls[0].cap_usd <= 0.05

    # Now simulate a model returning a secret: must fail-closed!
    async def fake_secret_call(request, *, parse, backend=None):
        raw = json.dumps({
            "soul_markdown": "# SOUL\nUse sk-ant-api03-1234567890abcdefghijklmnopqrstuvwxyz1234567890",
        })
        return model_call.CallOk(
            value=parse(raw),
            execution=model_call.Execution(None, cost_usd=0.001),
        )

    monkeypatch.setattr(chat_onboarding.model_call, "call", fake_secret_call)
    with pytest.raises(guardrails.BotMemoryGuardrailError):
        asyncio.run(
            chat_onboarding.generate_soul_draft(
                "manager-ops",
                runtime_root=tmp_path,
                task_summary="Second run",
                force=True,
                agent_settings=fake_settings,  # type: ignore[arg-type]
                role_config={"enabled": True, "timeout_seconds": 60},
            )
        )


def test_apply_and_dismiss_soul_draft(monkeypatch, tmp_path: Path):
    store: dict[str, str] = {
        chat_onboarding.ONBOARDING_STATE_SETTING_KEY: json.dumps({
            "manager-ops": {
                "state": "draft_ready",
                "goal": "Ops",
                "soul_draft": {
                    "draft_id": "sd_abc123def456",
                    "bot_id": "manager-ops",
                    "bot_name": "Ops Bot",
                    "mission": "Ops",
                    "proposed_soul": "# SOUL\n\n## Mission\n- Monitor alerts.\n",
                    "diff_preview": "+# SOUL",
                    "created_at": "2026-10-01T00:00:00+00:00",
                },
                "dismissed_card_ids": [],
            }
        })
    }
    written_memories: list[tuple[str, str, str]] = []
    updated_managers: list[tuple[str, dict[str, object]]] = []

    async def fake_get_manager(bot_id, pool=None):
        return {"id": bot_id, "name": "Ops Bot"}

    async def fake_get_settings(keys, pool=None):
        return {k: store[k] for k in keys if k in store}

    async def fake_update_setting(key, mutator, pool=None):
        store[key] = mutator(store.get(key))

    async def fake_write_bot_memory(bot_id, doc_key, content, **kwargs):
        written_memories.append((bot_id, doc_key, content))
        return {"version": 1, "sha256": "a" * 64}, []

    async def fake_update_manager(bot_id, values, conn=None, only_if_changed=False):
        updated_managers.append((bot_id, dict(values)))
        return {"id": bot_id}

    class _FakeAcquire:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    fake_pool = SimpleNamespace(acquire=lambda: _FakeAcquire())

    monkeypatch.setattr(chat_onboarding.db_managers, "get_manager", fake_get_manager)
    monkeypatch.setattr(chat_onboarding.db_system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(chat_onboarding.db_system_settings, "update_setting", fake_update_setting)
    monkeypatch.setattr(chat_onboarding.bot_memory, "write_bot_memory", fake_write_bot_memory)
    monkeypatch.setattr(chat_onboarding.db_managers, "update_manager", fake_update_manager)

    res = asyncio.run(
        chat_onboarding.apply_soul_draft(
            "manager-ops",
            draft_id="sd_abc123def456",
            runtime_root=tmp_path,
            pool=fake_pool,
        )
    )
    assert res["applied"] is True
    assert res["onboarding_state"] == "completed"
    assert len(written_memories) == 1
    assert written_memories[0][1] == "SOUL.md"
    assert len(updated_managers) == 1
    assert "Monitor alerts." in str(updated_managers[0][1]["system_prompt"])

    # Dismissing works cleanly too.
    dismissed = asyncio.run(chat_onboarding.dismiss_soul_draft("manager-ops"))
    assert dismissed["dismissed"] is True
    assert dismissed["onboarding_state"] == "dismissed"
