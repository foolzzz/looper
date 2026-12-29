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
