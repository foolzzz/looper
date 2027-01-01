"""Unit tests for smart_routing engine fixes: manager canary buckets, live worker routing_text, and already_on_tier."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import agent_settings, live_workers as lw_mod, smart_routing, smart_routing_engine
from looper.agents.live_workers import WorkerSessionSpec, _infer_live_worker_routing
from looper.agents.tiers import manager as manager_mod
from looper.db import agent_setting_layers, profile_registry as db_profiles


def test_manager_canary_buckets_distribute_across_tasks_and_sessions() -> None:
    """Distinct task/session keys must not collapse onto the constant bucket 42."""
    buckets = {
        smart_routing_engine.compute_canary_bucket("proj-a", f"task-{i}", "manager")
        for i in range(50)
    }
    assert len(buckets) >= 20
    assert any(b < 20 for b in buckets)
    assert any(b >= 20 for b in buckets)

    session_buckets = {
        smart_routing_engine.compute_canary_bucket(None, f"web:session-{i}", "manager")
        for i in range(50)
    }
    assert len(session_buckets) >= 20


def test_manager_load_agent_settings_forwards_project_id_and_task_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Manager._load_agent_settings forwards project_id and task_id (falling back to session.key)."""
    captured: list[dict[str, Any]] = []

    async def _fake_load_agent_settings(role: Any, **kwargs: Any) -> agent_settings.AgentSettings:
        captured.append({"role": role, **kwargs})
        return agent_settings.BUILTIN_SETTINGS

    async def _fake_hydrate() -> None:
        return None

    from looper.agents import account_pool

    monkeypatch.setattr(manager_mod, "load_agent_settings", _fake_load_agent_settings)
    monkeypatch.setattr(account_pool, "hydrate_bindings", _fake_hydrate)
    monkeypatch.setattr(account_pool, "get_pinned_account", lambda _k: None)

    mgr = object.__new__(manager_mod.ManagerAgent)
    mgr._definition = SimpleNamespace(id="manager")

    session_with_task = SimpleNamespace(
        key="task:web:task-123",
        session_id=None,
        sticky_pool_account_id=None,
        pool_account_override=None,
        _agent_settings=None,
        _pool_account_override=None,
        route=SimpleNamespace(kind=None, chat=None),
    )
    mgr._session_now = lambda: session_with_task  # type: ignore[method-assign]

    asyncio.run(
        mgr._load_agent_settings(
            fallback=False,
            routing_text="check status",
            project_id="proj-alpha",
            task_id="task-123",
        )
    )
    assert len(captured) == 1
    assert captured[0]["project_id"] == "proj-alpha"
    assert captured[0]["task_id"] == "task-123"

    # When task_id is None, fall back to session.key instead of None (which hashed to constant bucket 42).
    session_direct = SimpleNamespace(
        key="web:chat-999",
        session_id=None,
        sticky_pool_account_id=None,
        pool_account_override=None,
        route=SimpleNamespace(kind=None, chat=None),
    )
    mgr._session_now = lambda: session_direct  # type: ignore[method-assign]
    asyncio.run(
        mgr._load_agent_settings(
            fallback=False,
            routing_text="list active tasks",
        )
    )
    assert len(captured) == 2
    assert captured[1]["task_id"] == "web:chat-999"


def test_live_worker_routing_passes_real_prompt_and_classifies_readonly_prep_as_fast(tmp_path: Path) -> None:
    """Unpinned prep seat forwards real prompt text + read_code/readonly signals and classifies as fast."""
    spec = WorkerSessionSpec(
        dispatch_id="lw-prep-1",
        task_id="task-42",
        seat_key="prep",
        role_kind="work",
        role_key="prep",
        work_dir=str(tmp_path),
        prompt_file=tmp_path / "prompt.md",
        prompt_signature="sig",
        profile_id=None,
        project_id="proj-1",
        resume_session_id=None,
        routing_text="List changed files and summarize PR metadata.",
    )
    r_text, r_phase, r_readonly = _infer_live_worker_routing(spec)
    assert r_text == "List changed files and summarize PR metadata."
    assert r_phase == "read_code"
    assert r_readonly is True

    cfg = smart_routing.SmartRoutingConfig(
        enabled=True,
        rollout_percent=100,
        fast_profile_id="prof-fast",
        standard_profile_id="prof-std",
        deep_profile_id="prof-deep",
    )
    outcome = smart_routing_engine.evaluate_routing_sync(
        cfg,
        smart_routing_engine.RoutingContext(
            use_id="worker",
            text=r_text or "",
            project_id="proj-1",
            task_id="task-42",
            phase=r_phase,
            is_readonly_query=r_readonly,
            fallback_profile_id="prof-std",
        ),
    )
    assert outcome.routed is True
    assert outcome.tier == "fast"
    assert outcome.profile_id == "prof-fast"
    assert outcome.reason == "tier_match:fast"


def test_live_worker_explicit_profile_id_remains_untouched(tmp_path: Path) -> None:
    """Explicit profile_id dispatches must skip smart_routing inference completely."""
    spec = WorkerSessionSpec(
        dispatch_id="lw-explicit-1",
        task_id="task-42",
        seat_key="prep",
        role_kind="work",
        role_key="prep",
        work_dir=str(tmp_path),
        prompt_file=tmp_path / "prompt.md",
        prompt_signature="sig",
        profile_id="prof-explicit",
        project_id="proj-1",
        resume_session_id=None,
        routing_text="List changed files.",
    )
    assert _infer_live_worker_routing(spec) == (None, None, False)


def test_load_agent_settings_records_already_on_tier_observability_without_mutating_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When baseline already equals fast_profile_id, keep profile untouched but record smart_routing observability."""
    async def _run() -> None:
        baseline_id = agent_settings.BUILTIN_PROFILE.id
        cfg = smart_routing.SmartRoutingConfig(
            enabled=True,
            rollout_percent=100,
            fast_profile_id=baseline_id,
            standard_profile_id="prof-std",
            deep_profile_id="prof-deep",
        )

        async def _fake_list_layers(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            return []

        async def _fake_get_profile(*_a: Any, **_kw: Any) -> dict[str, Any] | None:
            return None

        async def _fake_get_config(**_kw: Any) -> smart_routing.SmartRoutingConfig:
            return cfg

        async def _fake_get_active_circuit(*_a: Any, **_kw: Any) -> None:
            return None

        async def _fake_check(settings: agent_settings.AgentSettings, *_a: Any, **_kw: Any) -> agent_settings.AgentSettings:
            return settings

        monkeypatch.setattr(agent_setting_layers, "list_layers", _fake_list_layers)
        monkeypatch.setattr(db_profiles, "get_profile", _fake_get_profile)
        monkeypatch.setattr(smart_routing, "get_config", _fake_get_config)
        monkeypatch.setattr(smart_routing_engine.db_circuit, "get_active_circuit", _fake_get_active_circuit)
        monkeypatch.setattr(agent_settings, "_check_profile_settings", _fake_check)

        resolved = await agent_settings.load_agent_settings(
            agent_settings.AgentType.MANAGER,
            project_id="proj-1",
            task_id="task-fast-1",
            routing_text="check status",
        )
        assert resolved.profile.id == baseline_id
        assert resolved.profile_chosen_by is None
        assert resolved.smart_routing is not None
        assert resolved.smart_routing["routed"] is False
        assert resolved.smart_routing["already_on_tier"] is True
        assert resolved.smart_routing["tier"] == "fast"
        assert resolved.smart_routing["reason"] == "tier_match:fast"

    asyncio.run(_run())


def test_strip_injected_routing_context_removes_playbooks_before_classification() -> None:
    """System-injected <matched_playbooks> blocks must not inflate prompt length into deep tier."""
    playbook_noise = "<matched_playbooks>\n" + ("SOP step: check metrics and logs.\n" * 60) + "</matched_playbooks>"
    combined = f"{playbook_noise}\n\n查一下当前服务健康状态和列表"
    assert len(combined) > 1500

    cleaned = smart_routing.strip_injected_routing_context(combined)
    assert "<matched_playbooks>" not in cleaned
    assert cleaned == "查一下当前服务健康状态和列表"

    decision = smart_routing.classify_turn_complexity(combined)
    assert decision.tier == "fast"
    assert "status_or_lookup_query" in decision.reasons

    # Truncated/unclosed injected block at tail is also stripped.
    truncated = "show status\n\n<matched_playbooks>\nSOP content truncated without closing tag..."
    assert smart_routing.strip_injected_routing_context(truncated) == "show status"


def test_fast_max_chars_calibration_for_chinese_readonly_summaries() -> None:
    """Chinese read-only ticket/status queries up to 500 chars classify as fast; mutations stay standard."""
    assert smart_routing.FAST_MAX_CHARS == 500
    zh_readonly = "请帮我巡检并汇总一下今天所有告警工单的状态列表：" + ("分片指标正常、" * 40)
    assert 200 < len(zh_readonly) <= smart_routing.FAST_MAX_CHARS
    decision = smart_routing.classify_turn_complexity(zh_readonly)
    assert decision.tier == "fast"

    zh_mutation = "请修复并修改今天所有告警工单的状态列表逻辑：" + ("分片指标异常、" * 40)
    assert 200 < len(zh_mutation) <= smart_routing.FAST_MAX_CHARS
    mutation_decision = smart_routing.classify_turn_complexity(zh_mutation)
    assert mutation_decision.tier == "standard"


def test_allow_upgrade_default_false_blocks_reverse_upgrade_and_permits_downgrade() -> None:
    """Default allow_upgrade=False blocks fast->deep/standard and standard->deep, while allowing downgrades."""
    cfg_no_upgrade = smart_routing.SmartRoutingConfig(
        enabled=True,
        rollout_percent=100,
        fast_profile_id="prof-fast",
        standard_profile_id="prof-std",
        deep_profile_id="prof-deep",
    )
    assert cfg_no_upgrade.allow_upgrade is False

    # Manager on fast baseline with long/deep prompt must NOT be reverse-upgraded to deep.
    deep_ctx = smart_routing_engine.RoutingContext(
        use_id="manager",
        text="root-cause analysis for concurrency deadlock across distributed services",
        project_id="proj-1",
        task_id="task-1",
        fallback_profile_id="prof-fast",
    )
    out_blocked = smart_routing_engine.evaluate_routing_sync(cfg_no_upgrade, deep_ctx)
    assert out_blocked.routed is False
    assert out_blocked.profile_id == "prof-fast"
    assert out_blocked.reason == "upgrade_disallowed"

    # Standard baseline with deep prompt also blocked when allow_upgrade=False.
    std_to_deep = smart_routing_engine.evaluate_routing_sync(
        cfg_no_upgrade,
        smart_routing_engine.RoutingContext(
            use_id="worker",
            text="root-cause analysis for deadlock",
            project_id="proj-1",
            task_id="task-1",
            fallback_profile_id="prof-std",
        ),
    )
    assert std_to_deep.routed is False
    assert std_to_deep.profile_id == "prof-std"
    assert std_to_deep.reason == "upgrade_disallowed"

    # Deep baseline with fast prompt IS downgraded (cost-saving).
    deep_to_fast = smart_routing_engine.evaluate_routing_sync(
        cfg_no_upgrade,
        smart_routing_engine.RoutingContext(
            use_id="worker",
            text="check status",
            project_id="proj-1",
            task_id="task-1",
            phase="read_code",
            is_readonly_query=True,
            fallback_profile_id="prof-deep",
        ),
    )
    assert deep_to_fast.routed is True
    assert deep_to_fast.profile_id == "prof-fast"
    assert deep_to_fast.reason == "tier_match:fast"

    # Direct resolve_routed_profile also enforces allow_upgrade=False.
    deep_decision = smart_routing.classify_turn_complexity("root-cause analysis for deadlock")
    direct_blocked = smart_routing.resolve_routed_profile(
        cfg_no_upgrade, deep_decision, fallback_profile_id="prof-fast"
    )
    assert direct_blocked["routed"] is False
    assert direct_blocked["profile_id"] == "prof-fast"
    assert direct_blocked["reason"] == "upgrade_disallowed"

    # Explicitly enabling allow_upgrade=True permits fast -> deep upgrade.
    cfg_allow_upgrade = smart_routing.SmartRoutingConfig(
        enabled=True,
        rollout_percent=100,
        allow_upgrade=True,
        fast_profile_id="prof-fast",
        standard_profile_id="prof-std",
        deep_profile_id="prof-deep",
    )
    out_upgraded = smart_routing_engine.evaluate_routing_sync(cfg_allow_upgrade, deep_ctx)
    assert out_upgraded.routed is True
    assert out_upgraded.profile_id == "prof-deep"
    assert out_upgraded.reason == "tier_match:deep"

    # Validation rejects non-bool allow_upgrade.
    with pytest.raises(smart_routing.SmartRoutingError):
        smart_routing.SmartRoutingConfig.from_mapping({"allow_upgrade": "yes"})


def test_live_worker_allow_smart_routing_opt_in_and_explicit_binding_preservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit profile_id skips smart_routing by default, and opts in when allow_smart_routing=True."""
    spec_opt_in = WorkerSessionSpec(
        dispatch_id="lw-optin-1",
        task_id="task-99",
        seat_key="prep",
        role_kind="work",
        role_key="prep",
        work_dir=str(tmp_path),
        prompt_file=tmp_path / "prompt.md",
        prompt_signature="sig",
        profile_id="prof-explicit-deep",
        project_id="proj-1",
        resume_session_id=None,
        routing_text="List changed files and check status.",
        allow_smart_routing=True,
    )
    r_text, r_phase, r_readonly = _infer_live_worker_routing(spec_opt_in)
    assert r_text == "List changed files and check status."
    assert r_phase == "read_code"
    assert r_readonly is True

    # Verify load_agent_settings honors allow_smart_routing=True vs False with explicit profile_id.
    async def _run() -> None:
        explicit_row = {
            "id": "prof-explicit-deep",
            "name": "Explicit Deep",
            "runtime_id": "rt-claude",
            "runtime_type": "claude-code",
            "provider_id": "prov-a",
            "model": "claude-opus-4-6",
            "effort": "high",
            "capabilities": ["resident", "tools"],
        }
        fast_row = {
            "id": "prof-fast-tier",
            "name": "Fast Tier",
            "runtime_id": "rt-claude",
            "runtime_type": "claude-code",
            "provider_id": "prov-a",
            "model": "claude-haiku-4-5",
            "effort": "medium",
            "capabilities": ["resident", "tools"],
        }
        cfg = smart_routing.SmartRoutingConfig(
            enabled=True,
            rollout_percent=100,
            fast_profile_id="prof-fast-tier",
            standard_profile_id="prof-std-tier",
            deep_profile_id="prof-explicit-deep",
        )

        async def _fake_list_layers(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            return []

        async def _fake_get_profile(pid: str, **_kw: Any) -> dict[str, Any] | None:
            if pid == "prof-explicit-deep":
                return explicit_row
            if pid == "prof-fast-tier":
                return fast_row
            return None

        async def _fake_get_config(**_kw: Any) -> smart_routing.SmartRoutingConfig:
            return cfg

        async def _fake_get_active_circuit(*_a: Any, **_kw: Any) -> None:
            return None

        async def _fake_api_keys_set(**_kw: Any) -> set[str]:
            return {"prov-a"}

        async def _fake_check(settings: agent_settings.AgentSettings, *_a: Any, **_kw: Any) -> agent_settings.AgentSettings:
            return settings

        from looper.agents import model_uses

        def _fake_parse(row: dict[str, Any]) -> Any:
            return SimpleNamespace(
                id=row["id"],
                name=row["name"],
                runtime=SimpleNamespace(type=row["runtime_type"], name=row["runtime_type"]),
                provider=SimpleNamespace(id=row["provider_id"], name=row["provider_id"]),
            )

        monkeypatch.setattr(agent_setting_layers, "list_layers", _fake_list_layers)
        monkeypatch.setattr(db_profiles, "get_profile", _fake_get_profile)
        monkeypatch.setattr(db_profiles, "api_keys_set", _fake_api_keys_set)
        monkeypatch.setattr(smart_routing, "get_config", _fake_get_config)
        monkeypatch.setattr(smart_routing_engine.db_circuit, "get_active_circuit", _fake_get_active_circuit)
        monkeypatch.setattr(agent_settings, "_check_profile_settings", _fake_check)
        monkeypatch.setattr(agent_settings, "_stored_profile", lambda row: _fake_parse(row))
        monkeypatch.setattr(model_uses, "_parse_profile", _fake_parse)
        monkeypatch.setattr(model_uses, "selection_incompatibilities", lambda *_a, **_kw: [])

        # Default (allow_smart_routing=False): explicit profile_id stays pinned.
        pinned = await agent_settings.load_agent_settings(
            agent_settings.AgentType.WORKER,
            project_id="proj-1",
            task_id="task-99",
            profile_id="prof-explicit-deep",
            routing_phase="read_code",
            routing_text="check status",
            routing_is_readonly=True,
        )
        assert pinned.profile.id == "prof-explicit-deep"
        assert pinned.smart_routing is None

        # Opt-in (allow_smart_routing=True): smart routing downgrades from explicit deep baseline to fast.
        opted_in = await agent_settings.load_agent_settings(
            agent_settings.AgentType.WORKER,
            project_id="proj-1",
            task_id="task-99",
            profile_id="prof-explicit-deep",
            routing_phase="read_code",
            routing_text="check status",
            routing_is_readonly=True,
            allow_smart_routing=True,
        )
        assert opted_in.profile.id == "prof-fast-tier"
        assert opted_in.smart_routing is not None
        assert opted_in.smart_routing["routed"] is True
        assert opted_in.smart_routing["tier"] == "fast"
        assert opted_in.smart_routing["baseline_profile_id"] == "prof-explicit-deep"

    asyncio.run(_run())

    # Verify dispatch API & MCP schemas expose allow_smart_routing.
    from looper.agents.ops import live_workers as lw_ops
    from looper.agents.v1_domains import live_workers as lw_v1, sessions as sessions_v1

    assert "allow_smart_routing" in lw_v1._WORKER_SPEC["properties"]
    assert "allow_smart_routing" in sessions_v1._SPAWN_WORKER_SPEC["properties"]
    assert "allow_smart_routing" in lw_ops._WORKER_SPEC_SCHEMA["properties"]

