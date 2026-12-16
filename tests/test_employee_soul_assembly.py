"""Unit tests for Digital Employee initial-state Prompt Assembly & SOUL.md synthesizer."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from looper.agents import employee_soul_assembly, persona
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import digital_employees as de_domain


def _patch_common(monkeypatch, *, managers: dict[str, dict | None], role_prompt: str = "Be concise and helpful.",
                  playbooks_by_mgr: dict[str, list[dict]] | None = None,
                  watches_by_mgr: dict[str, list[dict]] | None = None,
                  trust_by_mgr: dict[str, list[dict]] | None = None,
                  installs_by_mgr: dict[str, list[dict]] | None = None,
                  templates_by_mgr: dict[str, list[dict]] | None = None,
                  projects: list[dict] | None = None,
                  operator_text: str = "Timezone: UTC\nRole: Engineering lead"):
    async def _get_manager(mid: str, **kwargs):
        return managers.get(mid)

    async def _get_role_config(role: str):
        return {"role": role, "system_prompt": role_prompt, "default_prompt": "DEFAULT"}

    async def _resolve_profile(profile_override_id: str | None):
        return {
            "profile_id": profile_override_id or "prof-default",
            "profile_name": "Default Profile" if not profile_override_id else f"Profile {profile_override_id}",
            "runtime": "claude_cli",
            "model": "",
            "system_prompt_mode": "append",
            "harness_text": "Harness guardrails active.",
            "custom_prompt": "Always cite verified output.",
            "warning": "",
        }

    async def _optional_contracts(builtin: bool):
        return [("STABLE_CONTEXT_CONTRACT", "## Looper state\nStable block enabled.")] if builtin else []

    async def _installs(mid: str):
        return list((installs_by_mgr or {}).get(mid, []))

    async def _templates(mid: str):
        return list((templates_by_mgr or {}).get(mid, []))

    async def _projects():
        return list(projects or [])

    async def _playbooks(mid: str):
        return list((playbooks_by_mgr or {}).get(mid, []))

    async def _watches(mid: str):
        return list((watches_by_mgr or {}).get(mid, []))

    async def _trust(mid: str):
        return list((trust_by_mgr or {}).get(mid, []))

    async def _op_text():
        return operator_text

    monkeypatch.setattr(employee_soul_assembly.db_managers, "get_manager", _get_manager)
    monkeypatch.setattr(employee_soul_assembly.db_roles, "get_config", _get_role_config)
    monkeypatch.setattr(employee_soul_assembly, "_resolve_profile_summary", _resolve_profile)
    monkeypatch.setattr(employee_soul_assembly, "_safe_optional_contracts", _optional_contracts)
    monkeypatch.setattr(employee_soul_assembly, "_safe_installs", _installs)
    monkeypatch.setattr(employee_soul_assembly, "_safe_templates", _templates)
    monkeypatch.setattr(employee_soul_assembly, "_safe_projects", _projects)
    monkeypatch.setattr(employee_soul_assembly, "_safe_playbooks", _playbooks)
    monkeypatch.setattr(employee_soul_assembly, "_safe_watches", _watches)
    monkeypatch.setattr(employee_soul_assembly, "_safe_trust_policies", _trust)
    monkeypatch.setattr(employee_soul_assembly, "_safe_operator_profile_text", _op_text)


def test_default_manager_assembly_respects_operator_group_and_client_audiences(monkeypatch):
    monkeypatch.setattr(
        persona,
        "current",
        lambda: persona.Persona(name="Nova", address="Boss", tone="Direct and crisp", notes="Prefer bullet lists"),
    )
    _patch_common(
        monkeypatch,
        managers={
            "manager": {
                "id": "manager",
                "name": "Digital Employee",
                "description": "Primary assistant",
                "tools": "all",
                "task_scope": "all",
                "task_policy": "free",
                "enabled": True,
                "routing_mode": "global",
                "routing_aliases": ["main"],
                "routing_hint": "General engineering ops",
                "routing_priority": 100,
            }
        },
        projects=[{"id": "proj-1", "name": "Core Service"}],
        installs_by_mgr={
            "manager": [
                {"item_id": "skill-a", "kind": "skill", "name": "Code Review", "enabled": True, "inherited": True},
            ]
        },
        playbooks_by_mgr={
            "manager": [
                {
                    "playbook_id": "pb-pr",
                    "manager_id": "manager",
                    "slug": "pr-review",
                    "title": "PR Review Checklist",
                    "trigger_keywords": ["review", "PR", "MR"],
                    "sop_markdown": "1. Check CI status.\n2. Verify tests.",
                    "required_tools": ["looper_tasks"],
                    "stakes_level": "medium",
                    "enabled": True,
                    "version": 1,
                }
            ]
        },
    )

    op = asyncio.run(employee_soul_assembly.assemble_employee_soul("manager", audience="operator"))
    layers_op = {l["layer_id"]: l for l in op["layers"]}
    assert [l["layer_id"] for l in op["layers"]] == [
        "runtime_profile",
        "core_soul",
        "contracts_scope",
        "skills_mcp",
        "persona_profile",
        "initial_workspace_state",
        "on_demand_playbooks",
        "autonomy_posture",
    ]
    assert [l["envelope"] for l in op["layers"]] == [
        "system_prompt",
        "system_prompt",
        "system_prompt",
        "system_prompt",
        "turn_context",
        "turn_context",
        "turn_context",
        "autonomy",
    ]
    assert layers_op["runtime_profile"]["content"].index("Custom Prompt") < layers_op["runtime_profile"]["content"].index("Harness")
    assert layers_op["runtime_profile"]["status"] == "active"
    assert layers_op["core_soul"]["status"] == "active"
    assert layers_op["persona_profile"]["status"] == "active"
    assert layers_op["initial_workspace_state"]["edit_target"] == "config:identity"
    assert layers_op["core_soul"]["status_reason_zh"]
    assert layers_op["core_soul"]["status_reason_en"]
    assert "Boss" in layers_op["persona_profile"]["content"]
    assert "Engineering lead" in layers_op["persona_profile"]["content"]
    assert layers_op["on_demand_playbooks"]["status"] == "standby"
    assert layers_op["on_demand_playbooks"]["chars"] == 0
    assert op["budget"]["triggered_playbooks_chars"] == 0
    assert op["budget"]["needs_prompt_diet"] is False
    assert "# SOUL.md — Digital Employee (`manager`)" in op["soul_markdown"]
    assert "employee_id: manager" in op["soul_markdown"]

    # Shared group audience omits harness, operator role prompt, private address/tone/notes, and operator profile.
    grp = asyncio.run(employee_soul_assembly.assemble_employee_soul("manager", audience="group"))
    layers_grp = {l["layer_id"]: l for l in grp["layers"]}
    assert layers_grp["runtime_profile"]["status"] == "omitted"
    assert layers_grp["core_soul"]["status"] == "omitted"
    assert layers_grp["persona_profile"]["status"] == "active"
    assert "Nova" in layers_grp["persona_profile"]["content"]
    assert "Boss" not in layers_grp["persona_profile"]["content"]
    assert "Engineering lead" not in layers_grp["persona_profile"]["content"]
    assert "PUBLIC_PROMPT" in layers_grp["contracts_scope"]["source"]
    assert layers_grp["initial_workspace_state"]["status"] == "omitted"

    # API client audience uses CLIENT_CONTRACT, strips harness & operator role prompt, and isolates operator profile.
    cli = asyncio.run(employee_soul_assembly.assemble_employee_soul("manager", audience="client"))
    layers_cli = {l["layer_id"]: l for l in cli["layers"]}
    assert layers_cli["runtime_profile"]["status"] == "omitted"
    assert layers_cli["core_soul"]["status"] == "omitted"
    assert layers_cli["contracts_scope"]["source"] == "CLIENT_CONTRACT"
    assert "Nova" in layers_cli["persona_profile"]["content"]
    assert "Boss" not in layers_cli["persona_profile"]["content"]
    assert "Engineering lead" not in layers_cli["persona_profile"]["content"]


def test_scenario_employee_sample_message_simulation_and_prompt_diet_flag(monkeypatch):
    long_prompt = "Handle pull request reviews carefully. " * 60  # > 1500 chars
    _patch_common(
        monkeypatch,
        managers={
            "manager-review": {
                "id": "manager-review",
                "name": "PR Reviewer",
                "description": "Code review specialist",
                "system_prompt": long_prompt,
                "profile_id": "prof-review",
                "tools": "tasks",
                "task_scope": "projects",
                "scope_project_ids": ["proj-a"],
                "task_policy": "templates_only",
                "enabled": True,
                "routing_mode": "explicit_only",
                "routing_aliases": ["review", "pr"],
                "routing_hint": "Pull request reviews",
                "routing_priority": 50,
            }
        },
        projects=[
            {"id": "proj-a", "name": "Alpha"},
            {"id": "proj-b", "name": "Beta"},
        ],
        templates_by_mgr={
            "manager-review": [{"key": "review-pr", "name": "Review PR"}],
        },
        playbooks_by_mgr={
            "manager-review": [
                {
                    "playbook_id": "pb-sec",
                    "manager_id": "manager-review",
                    "slug": "security-audit",
                    "title": "Security Audit",
                    "trigger_keywords": ["security", "auth", "token"],
                    "sop_markdown": "Check auth boundary and token redaction.",
                    "required_tools": ["looper_tasks"],
                    "stakes_level": "high",
                    "enabled": True,
                    "version": 1,
                },
                {
                    "playbook_id": "pb-off",
                    "manager_id": "manager-review",
                    "slug": "disabled-pb",
                    "title": "Disabled",
                    "trigger_keywords": ["security"],
                    "sop_markdown": "Should not trigger.",
                    "required_tools": [],
                    "stakes_level": "low",
                    "enabled": False,
                    "version": 1,
                },
            ]
        },
        watches_by_mgr={
            "manager-review": [
                {"watch_id": "ew-1", "entity_kind": "pull_request", "entity_ref": "org/repo#9", "state": "watching", "human_takeover": False},
                {"watch_id": "ew-2", "entity_kind": "pull_request", "entity_ref": "org/repo#1", "state": "resolved", "human_takeover": False},
            ]
        },
        trust_by_mgr={
            "manager-review": [
                {
                    "policy_id": "tp-1",
                    "manager_id": "manager-review",
                    "action_class": "pr_approve",
                    "stakes_level": "high",
                    "autonomy_level": "L2_act_notify",
                    "consecutive_successes": 5,
                    "consecutive_rejections": 0,
                    "auto_demote_threshold": 2,
                }
            ]
        },
    )

    res = asyncio.run(
        employee_soul_assembly.assemble_employee_soul(
            "manager-review",
            audience="operator",
            sample_message="Please run a security audit on auth token handling",
        )
    )
    assert res["employee"]["builtin"] is False
    assert res["employee"]["active_watches"] == 1
    assert res["employee"]["enabled_playbooks"] == 1
    assert res["budget"]["needs_prompt_diet"] is True
    assert res["budget"]["triggered_playbooks_chars"] > 0
    assert len(res["matched_playbooks"]) == 1
    assert res["matched_playbooks"][0]["playbook"]["slug"] == "security-audit"

    by_id = {l["layer_id"]: l for l in res["layers"]}
    assert by_id["persona_profile"]["status"] == "omitted"
    assert "SCOPE_CONTRACT" in by_id["contracts_scope"]["source"]
    assert "Alpha" in by_id["initial_workspace_state"]["content"]
    assert "Beta" not in by_id["initial_workspace_state"]["content"]
    assert by_id["on_demand_playbooks"]["status"] == "active"
    assert "Check auth boundary" in by_id["on_demand_playbooks"]["content"]
    assert "pr_approve" in by_id["autonomy_posture"]["content"]


def test_v1_domain_soul_assembly_not_found_and_validation(monkeypatch):
    _patch_common(monkeypatch, managers={})
    op = {o.operation_id: o for o in de_domain.OPERATIONS}["digital_employees.soul_assembly"]

    with pytest.raises(PublicOpError) as exc_info:
        asyncio.run(de_domain.run(SimpleNamespace(), op, {"manager_id": "manager-missing"}, None, {}))
    assert exc_info.value.code is ErrorCode.NOT_FOUND

    with pytest.raises(PublicOpError) as exc_bad:
        asyncio.run(de_domain.run(SimpleNamespace(), op, {"manager_id": "manager", "audience": "bogus"}, None, {}))
    assert exc_bad.value.code is ErrorCode.INVALID


def test_resolve_profile_summary_extracts_id_and_runtime_name_from_runtime_spec(monkeypatch):
    async def _list_layers(_):
        return []

    monkeypatch.setattr(employee_soul_assembly.agent_setting_layers, "list_layers", _list_layers)
    monkeypatch.setattr(employee_soul_assembly.agent_settings, "index_layers", lambda raw, scope: {})
    monkeypatch.setattr(
        employee_soul_assembly,
        "resolve_agent_settings",
        lambda role, layers, scope: SimpleNamespace(
            profile=SimpleNamespace(
                id="prof-live",
                name="Live Profile",
                runtime=SimpleNamespace(id="rt-1", name="agy", type="agy"),
                model="model-x",
                custom_prompt="",
            ),
            harness=SimpleNamespace(text=""),
            system_prompt_mode="append",
        ),
    )

    summary = asyncio.run(employee_soul_assembly._resolve_profile_summary(None))
    assert summary["profile_id"] == "prof-live"
    assert summary["profile_name"] == "Live Profile"
    assert summary["runtime"] == "agy"
    assert summary["model"] == "model-x"
    assert "RuntimeSpec" not in summary["runtime"]
    assert "namespace(" not in summary["runtime"]

