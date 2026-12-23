"""Regression tests for OAuth pool host auto-resync, transient refresh cooldown,
Manager profile fallback, and unstarted employee-task coordinator retry/settlement.
"""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from looper.agents import account_pool, agent_settings, fallback_policy, live_workers
from looper.agents.bus import MessageBus
from looper.agents.failures import Failure, FailureCause
from looper.agents.profile_registry import builtin_resolved_profile
from looper.agents.tiers.manager import ManagerAgent, ProfileUnavailable


def _jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{header}.{body}.sig"


def _agy_token_json(
    *,
    access_token: str,
    refresh_token: str | None,
    expiry: datetime,
    sub: str = "sub-owner",
    email: str = "operator@example.com",
    unified: bool = True,
) -> str:
    payload = {
        "auth_method": "consumer",
        "unified": unified,
        "id_token": _jwt({
            "iss": "https://accounts.google.com",
            "sub": sub,
            "email": email,
            "email_verified": True,
        }),
        "token": {
            "access_token": access_token,
            "refresh_token": refresh_token or "",
            "token_type": "Bearer",
            "expiry": expiry.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        },
    }
    return json.dumps(payload)


def test_should_accept_refreshed_agy_allows_rotated_refresh_token_for_same_subject():
    now = datetime.now(timezone.utc)
    current = account_pool.parse_agy_credential(
        _agy_token_json(
            access_token="access-old",
            refresh_token="refresh-1",
            expiry=now - timedelta(minutes=1),
            sub="sub-user",
            email="user@example.com",
        )
    )
    rotated_same_subject = account_pool.parse_agy_credential(
        _agy_token_json(
            access_token="access-new",
            refresh_token="refresh-2",
            expiry=now + timedelta(hours=1),
            sub="sub-user",
            email="user@example.com",
        )
    )
    rotated_diff_subject = account_pool.parse_agy_credential(
        _agy_token_json(
            access_token="access-other",
            refresh_token="refresh-2",
            expiry=now + timedelta(hours=1),
            sub="sub-other",
            email="other@example.com",
        )
    )
    missing_refresh = account_pool.parse_agy_credential(
        _agy_token_json(
            access_token="access-new",
            refresh_token="",
            expiry=now + timedelta(hours=1),
            sub="sub-user",
            email="user@example.com",
        )
    )

    assert current.subject_hash == rotated_same_subject.subject_hash
    assert account_pool._should_accept_refreshed_agy(current, rotated_same_subject) is True
    assert account_pool._should_accept_refreshed_agy(current, rotated_diff_subject) is False
    assert account_pool._should_accept_refreshed_agy(current, missing_refresh) is False

    # Without subject_hash on either side, refresh_token rotation stays refused.
    no_subject_cur = replace(current, subject_hash="")
    assert account_pool._should_accept_refreshed_agy(no_subject_cur, rotated_same_subject) is False


def test_try_resync_provider_from_host_heals_signed_out_agy_and_ignores_unknown_subject(
    tmp_path: Path, monkeypatch
):
    now = datetime.now(timezone.utc)
    runtime_root = tmp_path / "runtime"
    home_dir = tmp_path / "home"
    account_id = "acct_111122223333"
    relpath = f"agy/{account_id}"
    vault_dir = runtime_root / ".local" / "accounts" / relpath
    vault_dir.mkdir(parents=True)

    old_json = _agy_token_json(
        access_token="access-expired",
        refresh_token="refresh-1",
        expiry=now - timedelta(minutes=5),
        sub="sub-owner",
        email="owner@example.com",
    )
    fresh_json = _agy_token_json(
        access_token="access-fresh",
        refresh_token="refresh-2",
        expiry=now + timedelta(hours=1),
        sub="sub-owner",
        email="owner@example.com",
    )
    old_parsed = account_pool.parse_agy_credential(old_json)
    (vault_dir / account_pool.AGY_UNIFIED_TOKEN_FILE).write_text(old_json, encoding="utf-8")

    # Stage host credential file under fake operator_home.
    host_cli = home_dir / ".gemini" / "antigravity-cli"
    host_cli.mkdir(parents=True)
    (host_cli / account_pool.AGY_UNIFIED_SESSION_FILE).write_text("", encoding="utf-8")
    (host_cli / account_pool.AGY_UNIFIED_TOKEN_FILE).write_text(fresh_json, encoding="utf-8")

    state = {
        "row": {
            "account_id": account_id,
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "owner@example.com",
            "email_hint": "owner@example.com",
            "subject_hash": old_parsed.subject_hash,
            "auth_slot": "unified",
            "status": "signed_out",
            "priority": 100,
            "storage_relpath": relpath,
            "last_error": "authentication required",
        },
        "cooldown_cleared": False,
    }

    async def fake_list_accounts(provider_id=None):
        return [dict(state["row"])] if provider_id in (None, "prov-agy-login") else []

    async def fake_update_account(aid, **kwargs):
        assert aid == account_id
        state["row"].update({k: v for k, v in kwargs.items() if v is not None})
        return dict(state["row"])

    async def fake_get_cooldown(aid, group):
        return {"account_id": aid, "quota_group": group, "reason": "auth_refresh_retry", "backoff_step": 1}

    async def fake_clear_cooldowns(aid, group=None):
        state["cooldown_cleared"] = True
        return 1

    monkeypatch.setattr(account_pool.instructions, "runtime_root", lambda: runtime_root)
    monkeypatch.setattr(account_pool.Path, "home", classmethod(lambda cls: home_dir))
    monkeypatch.setattr(account_pool.db_pool, "list_accounts", fake_list_accounts)
    monkeypatch.setattr(account_pool.db_pool, "update_account", fake_update_account)
    monkeypatch.setattr(account_pool.db_pool, "get_cooldown", fake_get_cooldown)
    monkeypatch.setattr(account_pool.db_pool, "clear_cooldowns", fake_clear_cooldowns)
    account_pool.reset_host_resync_state()

    async def scenario():
        # 1. Host holds a different subject -> never overwrites or enrolls.
        stranger_json = _agy_token_json(
            access_token="access-stranger",
            refresh_token="refresh-stranger",
            expiry=now + timedelta(hours=1),
            sub="sub-stranger",
            email="stranger@example.com",
        )
        (host_cli / account_pool.AGY_UNIFIED_TOKEN_FILE).write_text(stranger_json, encoding="utf-8")
        assert (
            await account_pool.try_resync_provider_from_host(
                "prov-agy-login", "agy", force=True, runtime_root=runtime_root, operator_home=home_dir, now=now
            )
            is None
        )
        assert state["row"]["status"] == "signed_out"

        # 2. Host holds fresh token for matching subject -> pool_launch_problem auto-heals!
        (host_cli / account_pool.AGY_UNIFIED_TOKEN_FILE).write_text(fresh_json, encoding="utf-8")
        account_pool.reset_host_resync_state()
        problem = await account_pool.pool_launch_problem("prov-agy-login")
        assert problem is None
        assert state["row"]["status"] == "active"
        assert state["row"]["last_error"] == ""
        assert state["cooldown_cleared"] is True
        vault_now = (vault_dir / account_pool.AGY_UNIFIED_TOKEN_FILE).read_text(encoding="utf-8")
        assert "access-fresh" in vault_now

    asyncio.run(scenario())


def test_handle_account_failure_login_transient_cooldown_and_host_resync(tmp_path: Path, monkeypatch):
    now = datetime.now(timezone.utc)
    runtime_root = tmp_path / "runtime"
    home_dir = tmp_path / "home"
    account_id = "acct_aaaabbbbcccc"
    relpath = f"agy/{account_id}"
    vault_dir = runtime_root / ".local" / "accounts" / relpath
    vault_dir.mkdir(parents=True)

    expired_json = _agy_token_json(
        access_token="access-expired",
        refresh_token="refresh-ok",
        expiry=now - timedelta(minutes=2),
        sub="sub-owner",
        email="owner@example.com",
    )
    expired_parsed = account_pool.parse_agy_credential(expired_json)
    (vault_dir / account_pool.AGY_UNIFIED_TOKEN_FILE).write_text(expired_json, encoding="utf-8")

    state: dict[str, object] = {
        "row": {
            "account_id": account_id,
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "owner@example.com",
            "email_hint": "owner@example.com",
            "subject_hash": expired_parsed.subject_hash,
            "auth_slot": "unified",
            "status": "active",
            "priority": 100,
            "storage_relpath": relpath,
            "last_error": "",
        },
        "cooldown": None,
    }

    async def fake_list_accounts(provider_id=None):
        return [dict(state["row"])]  # type: ignore[arg-type]

    async def fake_get_account(aid):
        return dict(state["row"]) if aid == account_id else None  # type: ignore[arg-type]

    async def fake_update_account(aid, **kwargs):
        row = state["row"]
        assert isinstance(row, dict)
        row.update({k: v for k, v in kwargs.items() if v is not None})
        return dict(row)

    async def fake_mark_status(aid, status, *, last_error=""):
        return await fake_update_account(aid, status=status, last_error=last_error)

    async def fake_get_cooldown(aid, group):
        cd = state["cooldown"]
        return dict(cd) if isinstance(cd, dict) and cd["quota_group"] == group else None

    async def fake_list_cooldowns(provider_id=None, account_id=None):
        cd = state["cooldown"]
        return [dict(cd)] if isinstance(cd, dict) else []

    async def fake_upsert_cooldown(aid, group, **kwargs):
        state["cooldown"] = {"account_id": aid, "quota_group": group, **kwargs}
        return dict(state["cooldown"])  # type: ignore[arg-type]

    async def fake_clear_cooldowns(aid, group=None):
        state["cooldown"] = None
        return 1

    monkeypatch.setattr(account_pool.instructions, "runtime_root", lambda: runtime_root)
    monkeypatch.setattr(account_pool.Path, "home", classmethod(lambda cls: home_dir))
    monkeypatch.setattr(account_pool.db_pool, "list_accounts", fake_list_accounts)
    monkeypatch.setattr(account_pool.db_pool, "get_account", fake_get_account)
    monkeypatch.setattr(account_pool.db_pool, "update_account", fake_update_account)
    monkeypatch.setattr(account_pool.db_pool, "mark_account_status", fake_mark_status)
    monkeypatch.setattr(account_pool.db_pool, "get_cooldown", fake_get_cooldown)
    monkeypatch.setattr(account_pool.db_pool, "list_cooldowns", fake_list_cooldowns)
    monkeypatch.setattr(account_pool.db_pool, "upsert_cooldown", fake_upsert_cooldown)
    monkeypatch.setattr(account_pool.db_pool, "clear_cooldowns", fake_clear_cooldowns)
    monkeypatch.setattr(account_pool.db_pool, "list_windows", AsyncMock(return_value=[]))
    monkeypatch.setattr(account_pool, "hydrate_bindings", AsyncMock())
    monkeypatch.setattr(account_pool, "_read_macos_keychain_password", lambda *a, **kw: None)
    account_pool.reset_host_resync_state()

    selection = account_pool.PoolAccountSelection(
        account_id=account_id,
        provider_id="prov-agy-login",
        runtime_type="agy",
        label="owner@example.com",
        auth_slot="unified",
        storage_relpath=relpath,
        quota_group="gemini",
    )

    async def scenario():
        # 1. Transient expired-token refresh failures use temporary cooldown for first 3 attempts.
        t = now
        for step in (1, 2, 3):
            await account_pool.handle_account_failure_and_next(
                selection,
                Failure(FailureCause.LOGIN),
                runtime_root=runtime_root,
                now=t,
            )
            assert state["row"]["status"] == "active"  # type: ignore[index]
            assert state["cooldown"]["reason"] == "auth_refresh_retry"  # type: ignore[index]
            assert state["cooldown"]["backoff_step"] == step  # type: ignore[index]
            t = state["cooldown"]["cooldown_until"] + timedelta(seconds=1)  # type: ignore[index]

        # 2. 4th consecutive failure marks signed_out.
        await account_pool.handle_account_failure_and_next(
            selection,
            Failure(FailureCause.LOGIN),
            runtime_root=runtime_root,
            now=t,
        )
        assert state["row"]["status"] == "signed_out"  # type: ignore[index]

        # 3. If host now holds a fresh token, handle_account_failure_and_next resyncs immediately and returns selection.
        host_cli = home_dir / ".gemini" / "antigravity-cli"
        host_cli.mkdir(parents=True, exist_ok=True)
        (host_cli / account_pool.AGY_UNIFIED_SESSION_FILE).write_text("", encoding="utf-8")
        fresh_json = _agy_token_json(
            access_token="access-resynced",
            refresh_token="refresh-rotated",
            expiry=t + timedelta(hours=1),
            sub="sub-owner",
            email="owner@example.com",
        )
        (host_cli / account_pool.AGY_UNIFIED_TOKEN_FILE).write_text(fresh_json, encoding="utf-8")
        res = await account_pool.handle_account_failure_and_next(
            selection,
            Failure(FailureCause.LOGIN),
            exclude=(account_id,),
            runtime_root=runtime_root,
            now=t,
        )
        assert res is not None
        assert res.account_id == account_id
        assert res.selection_source == "host_resync"
        assert state["row"]["status"] == "active"  # type: ignore[index]

        # 4. Unexpired rejected token (no newer host token) immediately marks signed_out on first LOGIN error.
        state["cooldown"] = None
        await account_pool.handle_account_failure_and_next(
            selection,
            Failure(FailureCause.LOGIN),
            runtime_root=runtime_root,
            now=t,
        )
        assert state["row"]["status"] == "signed_out"  # type: ignore[index]

    asyncio.run(scenario())


def test_manager_profile_fallback_walks_chain_and_respects_refuse(monkeypatch):
    base = builtin_resolved_profile()
    primary_profile = replace(
        base,
        id="agent-primary",
        name="primary",
        fallback_profile_id="agent-backup",
    )
    backup_profile = replace(
        base,
        id="agent-backup",
        name="backup",
        fallback_profile_id=None,
    )
    primary_no_fb = replace(base, id="agent-solo", name="solo", fallback_profile_id=None)

    primary_settings = agent_settings.AgentSettings(
        profile=primary_profile,
        profile_error="all 1 pooled login account(s) for provider 'prov-agy-login' are paused or signed out",
    )
    backup_settings = agent_settings.AgentSettings(profile=backup_profile, profile_error=None)
    solo_settings = agent_settings.AgentSettings(
        profile=primary_no_fb,
        profile_error="all 1 pooled login account(s) for provider 'prov-agy-login' are paused or signed out",
    )

    mgr = object.__new__(ManagerAgent)
    mgr._log = "manager-test"

    async def scenario():
        # 1. No fallback configured -> returns None (preserves original ProfileUnavailable behavior).
        assert await mgr._resolve_manager_profile_fallback(solo_settings) is None

        # 2. Fallback configured and healthy -> returns backup AgentSettings.
        monkeypatch.setattr(
            agent_settings,
            "fallback_settings",
            AsyncMock(return_value=backup_settings),
        )
        resolved = await mgr._resolve_manager_profile_fallback(primary_settings)
        assert resolved is backup_settings

        # 3. Cross-runtime fallback refused -> raises ProfileUnavailable with refusal message.
        monkeypatch.setattr(
            agent_settings,
            "fallback_settings",
            AsyncMock(
                side_effect=fallback_policy.CrossRuntimeFallbackRefused(
                    {"name": "primary", "runtime": "agy", "provider": "agy-login"},
                    {"name": "backup", "runtime": "dsh", "provider": "ark"},
                )
            ),
        )
        with pytest.raises(ProfileUnavailable, match="cross_runtime_fallback_refused"):
            await mgr._resolve_manager_profile_fallback(primary_settings)

    asyncio.run(scenario())


def test_unstarted_employee_task_retries_with_full_requirement_then_fails_cleanly(
    tmp_path: Path, monkeypatch
):
    from looper.db import activity as db_activity, live_workers as db_lw, tasks as db_tasks

    bus = MessageBus(tmp_path)
    published = []
    orig_publish = bus.publish

    async def capture_publish(envelope):
        published.append(envelope)
        return await orig_publish(envelope)

    bus.publish = capture_publish  # type: ignore[method-assign]

    coord = live_workers.LiveWorkerPool(bus=bus)
    coord.unstarted_retry_delays = (0.02, 0.02)

    task_row = {
        "id": "task-unstarted-1",
        "project_id": "proj-1",
        "manager_id": "manager-bot",
        "title": "Incident triage",
        "name": "Incident triage",
        "requirement": "Investigate alert ep-123456 and dispatch lanes.",
        "work_dir": "/tmp/work",
        "status": "executing",
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:web:task-unstarted-1",
    }
    dispatches_state: list[dict] = []
    finished_calls: list[dict] = []

    async def fake_get_task(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_list_dispatches(task_id=None, **kwargs):
        return list(dispatches_state)

    async def fake_finish_task(**kwargs):
        finished_calls.append(kwargs)
        task_row["status"] = kwargs["status"]
        return {"ok": True}

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_lw, "list_dispatches", fake_list_dispatches)
    monkeypatch.setattr(db_activity, "insert_activity", AsyncMock(return_value=1))
    monkeypatch.setattr(coord, "finish_task", fake_finish_task)

    async def scenario():
        # Attempt 1 -> schedules retry 1/2 and publishes full requirement on wake.
        res1 = await coord.handle_unstarted_coordinator_failure(
            task_row["id"], error="all 1 pooled login account(s) are signed out"
        )
        assert res1 == "retry_scheduled"
        await asyncio.sleep(0.08)
        assert len(published) == 1
        env1 = published[0]
        assert env1.metadata["live_worker_wake"]["reason"] == "task_start_retry"
        assert "Investigate alert ep-123456 and dispatch lanes." in env1.payload["text"]

        # Attempt 2 -> schedules retry 2/2.
        res2 = await coord.handle_unstarted_coordinator_failure(
            task_row["id"], error="still unavailable"
        )
        assert res2 == "retry_scheduled"
        await asyncio.sleep(0.08)
        assert len(published) == 2

        # Attempt 3 -> retries exhausted, settles task as failed.
        res3 = await coord.handle_unstarted_coordinator_failure(
            task_row["id"], error="still unavailable"
        )
        assert res3 == "failed"
        assert len(finished_calls) == 1
        assert finished_calls[0]["status"] == "failed"
        assert "Coordinator failed to start after 3 attempts" in finished_calls[0]["summary"]

        # If a worker dispatch already exists, never retries or fails.
        task_row["status"] = "executing"
        dispatches_state.append({"id": "lw-1", "state": "working"})
        res_has = await coord.handle_unstarted_coordinator_failure(task_row["id"], error="err")
        assert res_has == "has_dispatches"

        await coord.stop_all()

    asyncio.run(scenario())


def test_wake_left_running_employee_tasks_sends_full_requirement_when_unstarted(
    tmp_path: Path, monkeypatch
):
    from looper.agents import serve
    from looper.db import live_workers as db_lw, tasks as db_tasks

    bus = MessageBus(tmp_path)
    published = []
    orig_publish = bus.publish

    async def capture_publish(envelope):
        published.append(envelope)
        return await orig_publish(envelope)

    bus.publish = capture_publish  # type: ignore[method-assign]
    coord = live_workers.LiveWorkerPool(bus=bus)
    wake_calls: list[tuple[str, str]] = []

    async def fake_wake(task_id, *, reason="room", summary=""):
        wake_calls.append((task_id, reason))
        return True

    monkeypatch.setattr(coord, "wake_coordinator", fake_wake)

    tasks_by_id = {
        "task-zero": {
            "id": "task-zero",
            "manager_id": "manager-bot",
            "title": "Unstarted task",
            "requirement": "Full requirement text for restart recovery.",
            "work_dir": "/tmp/work",
            "status": "executing",
            "coordinator_mode": "employee",
            "coordinator_session_key": "task:web:task-zero",
        },
        "task-started": {
            "id": "task-started",
            "manager_id": "manager-bot",
            "title": "Started task",
            "requirement": "Already had workers.",
            "work_dir": "/tmp/work",
            "status": "executing",
            "coordinator_mode": "employee",
            "coordinator_session_key": "task:web:task-started",
        },
    }

    async def fake_list_dispatches(task_id=None, **kwargs):
        return [] if task_id == "task-zero" else [{"id": "lw-existing", "state": "released"}]

    async def fake_get_task(task_id):
        return tasks_by_id.get(task_id)

    monkeypatch.setattr(db_lw, "list_dispatches", fake_list_dispatches)
    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)

    async def scenario():
        await serve.wake_left_running_employee_tasks(coord, ["task-zero", "task-started"])
        assert len(published) == 1
        assert published[0].metadata["live_worker_wake"]["reason"] == "server_restart"
        assert "Full requirement text for restart recovery." in published[0].payload["text"]
        assert wake_calls == [("task-started", "server_restart")]

    asyncio.run(scenario())


def test_provider_auth_mode_host_vs_pool_precedence_and_agent_settings(monkeypatch):
    from looper.agents.profile_registry import (
        ApiProtocol,
        AuthKind,
        Launcher,
        ModelSpec,
        ProviderSpec,
        ResolvedModel,
        RuntimeSpec,
    )

    account_pool.reset_locks()
    stored: dict[str, str | None] = {}

    async def fake_get_settings(keys, pool=None):
        return {k: stored[k] for k in keys if k in stored and stored[k] is not None}

    async def fake_put_settings(values, pool=None):
        stored.update(values)

    async def fake_resolve_oauth(pid):
        assert pid == "prov-agy-login"
        return ({"id": pid, "auth": "oauth", "oauth_runtime_type": "agy"}, "agy")

    monkeypatch.setattr(account_pool.db_system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(account_pool.db_system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(account_pool, "_resolve_oauth_provider", fake_resolve_oauth)
    monkeypatch.setattr(account_pool, "has_pooled_accounts", AsyncMock(return_value=True))
    monkeypatch.setattr(
        account_pool,
        "pool_launch_problem",
        AsyncMock(return_value="all 1 pooled login account(s) are signed out"),
    )

    provider = ProviderSpec(
        id="prov-agy-login",
        name="agy-login",
        vendor_type="agy-login",
        auth=AuthKind.OAUTH,
        oauth_runtime_type="agy",
        enabled=True,
    )
    runtime = RuntimeSpec(
        id="rt-agy",
        name="agy",
        type="agy",
        executable="/usr/local/bin/agy",
        capabilities=builtin_resolved_profile().runtime.capabilities,
        launcher=Launcher.NATIVE,
    )
    model = ModelSpec(
        id="model-1",
        provider_id="prov-agy-login",
        name="gemini-4-hydrogen-medium",
        protocol=ApiProtocol.OPENAI_RESPONSES,
    )
    base = builtin_resolved_profile()
    endpoint = replace(
        base.resolved_model.endpoint,
        provider_id="prov-agy-login",
        protocol=ApiProtocol.OPENAI_RESPONSES,
    )
    resolved_profile = replace(
        base,
        id="agent-agy",
        name="agy/test",
        runtime=runtime,
        model_id="model-1",
        resolved_model=ResolvedModel(model=model, provider=provider, endpoint=endpoint),
        agent_teams=False,
        fallback_profile_id=None,
    )
    monkeypatch.setattr(agent_settings, "profile_problem", lambda *a, **kw: None)
    monkeypatch.setattr(agent_settings, "_login_problem", AsyncMock(return_value=None))
    monkeypatch.setattr(account_pool, "unpooled_new_session_problem", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_settings, "_profile_cost_source", lambda *a, **kw: agent_settings.CostSource.RUNTIME)

    async def scenario():
        # Default unset mode = pool -> blocked when pooled account is signed out.
        assert await account_pool.should_use_host_oauth_login("prov-agy-login", "agy") is False
        checked_pool = await agent_settings._check_profile_settings(
            agent_settings.AgentSettings(profile=resolved_profile),
            agent_settings.AgentType.MANAGER,
        )
        assert checked_pool.profile_error is not None and "signed out" in checked_pool.profile_error

        # Switch provider to host mode -> bypasses pool_launch_problem and uses host CLI login!
        assert await account_pool.set_provider_auth_mode("prov-agy-login", "host") == "host"
        assert await account_pool.should_use_host_oauth_login("prov-agy-login", "agy") is True
        checked_host = await agent_settings._check_profile_settings(
            agent_settings.AgentSettings(profile=resolved_profile),
            agent_settings.AgentType.MANAGER,
        )
        assert checked_host.profile_error is None
        assert checked_host.pool_account is None

        # Explicit session pin to a pooled account overrides provider host mode.
        await account_pool.pin_session_account("manager:op-1", "acct_111122223333")
        assert (
            await account_pool.should_use_host_oauth_login(
                "prov-agy-login", "agy", session_key="manager:op-1", profile_id="agent-agy"
            )
            is False
        )
        # Switch provider back to pool, but pin session to __host__ -> uses host login!
        await account_pool.set_provider_auth_mode("prov-agy-login", "pool")
        await account_pool.pin_session_account("manager:op-1", account_pool.HOST_LOGIN_ACCOUNT_ID)
        assert (
            await account_pool.should_use_host_oauth_login(
                "prov-agy-login", "agy", session_key="manager:op-1", profile_id="agent-agy"
            )
            is True
        )
        # Profile binding to __host__ also forces host login.
        await account_pool.bind_profile_account("agent-agy", account_pool.HOST_LOGIN_ACCOUNT_ID)
        assert (
            await account_pool.should_use_host_oauth_login(
                "prov-agy-login", "agy", profile_id="agent-agy"
            )
            is True
        )
        account_pool.reset_locks()

    asyncio.run(scenario())


def test_agy_link_system_oauth_token_links_unified_artifacts_and_cleans_stale_copies(
    tmp_path: Path, monkeypatch
):
    from looper.agents.runtimes import agy

    fake_home = tmp_path / "home"
    sys_gemini = fake_home / ".gemini"
    sys_cli = sys_gemini / "antigravity-cli"
    sys_cli.mkdir(parents=True)
    unified_marker = sys_gemini / "antigravity-unified-session"
    unified_marker.write_text("", encoding="utf-8")
    install_id = sys_cli / "installation_id"
    install_id.write_text("inst-abc\n", encoding="utf-8")
    unified_token = sys_cli / "antigravity-oauth-token-unified"
    unified_token.write_text('{"token":{"access_token":"host-unified"}}\n', encoding="utf-8")

    monkeypatch.setattr(agy.child_env, "inherited", lambda: {"HOME": str(fake_home)})

    private_home = tmp_path / "private-gemini"
    (private_home / "antigravity-cli").mkdir(parents=True)
    # Plant a stale regular copy of legacy token (not present on host -> must be removed!).
    stale_legacy = private_home / "antigravity-cli" / "antigravity-oauth-token"
    stale_legacy.write_text('{"access_token":"stale-copy"}\n', encoding="utf-8")

    agy._link_system_oauth_token(private_home)

    assert (private_home / "antigravity-unified-session").is_symlink()
    assert (private_home / "antigravity-unified-session").resolve() == unified_marker.resolve()
    assert (private_home / "antigravity-cli" / "installation_id").is_symlink()
    assert (private_home / "antigravity-cli" / "antigravity-oauth-token-unified").is_symlink()
    assert (private_home / "antigravity-cli" / "antigravity-oauth-token-unified").resolve() == unified_token.resolve()
    assert not stale_legacy.exists() and not stale_legacy.is_symlink()

    # Now simulate macOS Keychain mode (host removes file token while keeping unified marker + installation_id).
    unified_token.unlink()
    agy._link_system_oauth_token(private_home)
    assert not (private_home / "antigravity-cli" / "antigravity-oauth-token-unified").is_symlink()
    assert not (private_home / "antigravity-cli" / "antigravity-oauth-token-unified").exists()
    assert (private_home / "antigravity-unified-session").is_symlink()
    assert (private_home / "antigravity-cli" / "installation_id").is_symlink()


def test_provider_pool_v1_modes_and_host_sentinel(monkeypatch):
    from looper.agents.v1_domains import provider_pool as api_pool

    account_pool.reset_locks()
    stored: dict[str, str | None] = {}

    async def fake_get_settings(keys, pool=None):
        return {k: stored[k] for k in keys if k in stored and stored[k] is not None}

    async def fake_put_settings(values, pool=None):
        stored.update(values)

    async def fake_resolve_oauth(pid):
        return ({"id": pid, "auth": "oauth", "oauth_runtime_type": "agy"}, "agy")

    monkeypatch.setattr(account_pool.db_system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(account_pool.db_system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(account_pool, "_resolve_oauth_provider", fake_resolve_oauth)

    rotated: list[str] = []

    class FakeManagers:
        async def rotate_provider_accounts(self, pid: str):
            rotated.append(pid)
            return []

        async def rotate_session_account(self, skey: str):
            rotated.append(skey)
            return []

    server = type("FakeServer", (), {"_managers": FakeManagers(), "_runtime_root": None})()
    ops_by_id = {op.operation_id: op for op in api_pool.OPERATIONS}

    async def scenario():
        res_set = await api_pool.run(
            server,
            ops_by_id["provider_pool.set_mode"],
            {"provider_id": "prov-agy-login", "mode": "host"},
            None,
            {},
        )
        assert res_set == {"provider_id": "prov-agy-login", "mode": "host", "modes": {"prov-agy-login": "host"}}
        assert "prov-agy-login" in rotated

        res_modes = await api_pool.run(server, ops_by_id["provider_pool.modes"], {}, None, {})
        assert res_modes == {"modes": {"prov-agy-login": "host"}}

        # __host__ sentinel is accepted by pin_session_account & bind_profile_account without DB lookup.
        res_pin = await api_pool.run(
            server,
            ops_by_id["provider_pool.pin_session_account"],
            {"session_key": "manager:main", "account_id": "__host__"},
            None,
            {},
        )
        assert res_pin == {"session_key": "manager:main", "account_id": "__host__"}

        res_bind = await api_pool.run(
            server,
            ops_by_id["provider_pool.bind_profile_account"],
            {"profile_id": "agent-agy", "account_id": "__host__"},
            None,
            {},
        )
        assert res_bind == {"profile_id": "agent-agy", "account_id": "__host__"}
        account_pool.reset_locks()

    asyncio.run(scenario())


def test_coordinator_wake_failure_after_workers_done_retries_and_settles_failed(
    tmp_path: Path, monkeypatch
):
    from looper.db import activity as db_activity, live_workers as db_lw, tasks as db_tasks

    bus = MessageBus(tmp_path)
    published = []
    orig_publish = bus.publish

    async def capture_publish(envelope):
        published.append(envelope)
        return await orig_publish(envelope)

    bus.publish = capture_publish  # type: ignore[method-assign]

    coord = live_workers.LiveWorkerPool(bus=bus)
    coord.unstarted_retry_delays = (0.02, 0.02)

    task_row = {
        "id": "task-post-worker-1",
        "project_id": "proj-1",
        "manager_id": "manager-bot",
        "title": "Finalize triage",
        "name": "Finalize triage",
        "requirement": "Run workers and finalize report.",
        "work_dir": "/tmp/work",
        "status": "executing",
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:web:task-post-worker-1",
    }
    dispatches_state = [
        {"id": "lw-1", "state": "idle"},
        {"id": "lw-2", "state": "released"},
    ]
    finished_calls: list[dict] = []
    activities: list[str] = []

    async def fake_get_task(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_get_task_coordinator(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_list_dispatches(task_id=None, **kwargs):
        return list(dispatches_state)

    async def fake_finish_task(**kwargs):
        finished_calls.append(kwargs)
        task_row["status"] = kwargs["status"]
        return {"ok": True}

    async def fake_insert_activity(**kwargs):
        activities.append(str(kwargs.get("summary") or ""))
        return len(activities)

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_lw, "get_task_coordinator", fake_get_task_coordinator)
    monkeypatch.setattr(db_lw, "list_dispatches", fake_list_dispatches)
    monkeypatch.setattr(db_activity, "insert_activity", fake_insert_activity)
    monkeypatch.setattr(coord, "finish_task", fake_finish_task)

    async def scenario():
        # Attempt 1 after worker_completed wake failure -> schedules coordinator_retry with finish reminder.
        res1 = await coord.handle_coordinator_wake_failure(
            task_row["id"],
            error="agy session setup timed out (TimeoutError)",
            wake_reason="worker_completed",
        )
        assert res1 == "retry_scheduled"
        assert any("Coordinator wake (worker_completed) failed" in a for a in activities)
        await asyncio.sleep(0.08)
        assert len(published) == 1
        env1 = published[0]
        assert env1.metadata["live_worker_wake"]["reason"] == "coordinator_retry"
        assert "looper_worker_list" in env1.payload["text"]
        assert "looper_task_finish" in env1.payload["text"]

        # Attempt 2 when coordinator_retry also fails -> schedules retry 2/2.
        res2 = await coord.handle_coordinator_wake_failure(
            task_row["id"],
            error="resident_busy",
            wake_reason="coordinator_retry",
        )
        assert res2 == "retry_scheduled"
        await asyncio.sleep(0.08)
        assert len(published) == 2
        assert published[1].metadata["live_worker_wake"]["reason"] == "coordinator_retry"

        # Clearing retry state resets attempts back to 0.
        coord.clear_coordinator_retry(task_row["id"])
        assert task_row["id"] not in coord._unstarted_retry_attempts

        # Re-drive 2 retries then 3rd failure settles the task as failed.
        assert await coord.handle_coordinator_wake_failure(
            task_row["id"], error="err-1", wake_reason="worker_completed"
        ) == "retry_scheduled"
        await asyncio.sleep(0.08)
        assert await coord.handle_coordinator_wake_failure(
            task_row["id"], error="err-2", wake_reason="coordinator_retry"
        ) == "retry_scheduled"
        await asyncio.sleep(0.08)
        res3 = await coord.handle_coordinator_wake_failure(
            task_row["id"], error="err-final", wake_reason="coordinator_retry"
        )
        assert res3 == "failed"
        assert len(finished_calls) == 1
        assert finished_calls[0]["status"] == "failed"
        assert finished_calls[0]["skip_pending_review"] is True
        assert finished_calls[0]["override_consensus"] is True
        assert "Coordinator failed after 3 attempts (wake=coordinator_retry, no active workers)" in finished_calls[0]["summary"]
        assert "err-final" in finished_calls[0]["summary"]

        await coord.stop_all()

    asyncio.run(scenario())


def test_coordinator_wake_failure_after_restart_with_historical_dispatch_retries_full_requirement(
    tmp_path: Path, monkeypatch
):
    from looper.db import activity as db_activity, live_workers as db_lw, tasks as db_tasks

    bus = MessageBus(tmp_path)
    published = []
    orig_publish = bus.publish

    async def capture_publish(envelope):
        published.append(envelope)
        return await orig_publish(envelope)

    bus.publish = capture_publish  # type: ignore[method-assign]

    coord = live_workers.LiveWorkerPool(bus=bus)
    coord.unstarted_retry_delays = (0.02, 0.02)

    task_row = {
        "id": "task-restart-1",
        "project_id": "proj-1",
        "manager_id": "manager-bot",
        "title": "Restarted alert triage",
        "name": "Restarted alert triage",
        "requirement": "Full requirement text that must survive restart retry.",
        "work_dir": "/tmp/work",
        "status": "executing",
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:web:task-restart-1",
    }
    historical_dispatches = [{"id": "lw-old-fail", "state": "failed"}]
    finished_calls: list[dict] = []

    async def fake_get_task(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_list_dispatches(task_id=None, **kwargs):
        return list(historical_dispatches)

    async def fake_finish_task(**kwargs):
        finished_calls.append(kwargs)
        task_row["status"] = kwargs["status"]
        return {"ok": True}

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_lw, "list_dispatches", fake_list_dispatches)
    monkeypatch.setattr(db_activity, "insert_activity", AsyncMock(return_value=1))
    monkeypatch.setattr(coord, "finish_task", fake_finish_task)

    async def scenario():
        # Restart wake failed with resident_busy -> retries with full requirement via reason="restart_retry".
        res1 = await coord.handle_coordinator_wake_failure(
            task_row["id"], error="resident_busy", wake_reason="restart"
        )
        assert res1 == "retry_scheduled"
        await asyncio.sleep(0.08)
        assert len(published) == 1
        env1 = published[0]
        assert env1.metadata["live_worker_wake"]["reason"] == "restart_retry"
        assert "Full requirement text that must survive restart retry." in env1.payload["text"]
        assert "Automatic restart retry 1/2" in env1.payload["text"]

        # Subsequent restart_retry failure preserves full_requirement=True.
        res2 = await coord.handle_coordinator_wake_failure(
            task_row["id"], error="resident_busy", wake_reason="restart_retry"
        )
        assert res2 == "retry_scheduled"
        await asyncio.sleep(0.08)
        assert len(published) == 2
        env2 = published[1]
        assert env2.metadata["live_worker_wake"]["reason"] == "restart_retry"
        assert "Full requirement text that must survive restart retry." in env2.payload["text"]
        assert "Automatic restart retry 2/2" in env2.payload["text"]

        # Exhausted -> settles failed.
        res3 = await coord.handle_coordinator_wake_failure(
            task_row["id"], error="resident_busy", wake_reason="restart_retry"
        )
        assert res3 == "failed"
        assert len(finished_calls) == 1
        assert finished_calls[0]["status"] == "failed"
        assert "wake=restart_retry" in finished_calls[0]["summary"]

        await coord.stop_all()

    asyncio.run(scenario())


def test_coordinator_wake_failure_skips_when_workers_active_or_become_active(
    tmp_path: Path, monkeypatch
):
    from looper.db import activity as db_activity, live_workers as db_lw, tasks as db_tasks

    bus = MessageBus(tmp_path)
    published = []
    orig_publish = bus.publish

    async def capture_publish(envelope):
        published.append(envelope)
        return await orig_publish(envelope)

    bus.publish = capture_publish  # type: ignore[method-assign]

    coord = live_workers.LiveWorkerPool(bus=bus)
    coord.unstarted_retry_delays = (0.04, 0.04)

    task_row = {
        "id": "task-active-1",
        "project_id": "proj-1",
        "manager_id": "manager-bot",
        "title": "Active worker task",
        "requirement": "Do work.",
        "work_dir": "/tmp/work",
        "status": "executing",
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:web:task-active-1",
    }
    dispatches_state: list[dict] = [{"id": "lw-1", "state": "working"}]
    finished_calls: list[dict] = []

    async def fake_get_task(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_get_task_coordinator(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_list_dispatches(task_id=None, **kwargs):
        return list(dispatches_state)

    async def fake_finish_task(**kwargs):
        finished_calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_lw, "get_task_coordinator", fake_get_task_coordinator)
    monkeypatch.setattr(db_lw, "list_dispatches", fake_list_dispatches)
    monkeypatch.setattr(db_activity, "insert_activity", AsyncMock(return_value=1))
    monkeypatch.setattr(coord, "finish_task", fake_finish_task)

    async def scenario():
        # 1. Worker already working -> returns active_workers without scheduling or failing.
        coord._unstarted_retry_attempts[task_row["id"]] = 1
        res_working = await coord.handle_coordinator_wake_failure(
            task_row["id"], error="resident_busy", wake_reason="worker_completed"
        )
        assert res_working == "active_workers"
        assert task_row["id"] not in coord._unstarted_retry_attempts
        assert finished_calls == []
        assert published == []

        # 2. Scheduled retry skips sending duplicate wake if a worker becomes active before timer fires.
        dispatches_state[:] = [{"id": "lw-1", "state": "idle"}]
        res_sched = await coord.handle_coordinator_wake_failure(
            task_row["id"], error="resident_busy", wake_reason="worker_completed"
        )
        assert res_sched == "retry_scheduled"
        dispatches_state[:] = [{"id": "lw-1", "state": "working"}]
        await asyncio.sleep(0.1)
        assert published == []
        assert task_row["id"] not in coord._unstarted_retry_attempts
        assert finished_calls == []

        await coord.stop_all()

    asyncio.run(scenario())


def test_coordinator_wake_failure_ignores_manual_chat_turn_with_finished_dispatches(
    tmp_path: Path, monkeypatch
):
    from looper.db import activity as db_activity, live_workers as db_lw, tasks as db_tasks

    bus = MessageBus(tmp_path)
    coord = live_workers.LiveWorkerPool(bus=bus)
    coord.unstarted_retry_delays = (0.02,)

    task_row = {
        "id": "task-manual-1",
        "project_id": "proj-1",
        "manager_id": "manager-bot",
        "title": "Interactive task",
        "requirement": "Interactive work.",
        "work_dir": "/tmp/work",
        "status": "executing",
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:web:task-manual-1",
    }
    dispatches_state = [{"id": "lw-1", "state": "idle"}]
    finished_calls: list[dict] = []

    async def fake_get_task(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_list_dispatches(task_id=None, **kwargs):
        return list(dispatches_state)

    async def fake_finish_task(**kwargs):
        finished_calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_lw, "list_dispatches", fake_list_dispatches)
    monkeypatch.setattr(db_activity, "insert_activity", AsyncMock(return_value=1))
    monkeypatch.setattr(coord, "finish_task", fake_finish_task)

    async def scenario():
        res = await coord.handle_coordinator_wake_failure(
            task_row["id"], error="transient error", wake_reason=None
        )
        assert res == "manual_turn"
        assert task_row["id"] not in coord._unstarted_retry_timers
        assert finished_calls == []

        # With zero dispatches, delegates to handle_unstarted_coordinator_failure (existing behavior).
        dispatches_state.clear()
        res_empty = await coord.handle_coordinator_wake_failure(
            task_row["id"], error="startup failed", wake_reason=None
        )
        assert res_empty == "retry_scheduled"
        await coord.stop_all()

    asyncio.run(scenario())


def test_manager_routes_non_scheduled_employee_wake_failure_and_clears_retry_on_success(monkeypatch):
    from types import SimpleNamespace

    from looper.agents import projects as projects_mod
    from looper.agents.message import AgentAddress, MessageEnvelope, MessageType
    from looper.db import live_workers as db_lw, tasks as db_tasks

    wake_failures: list[tuple[str, str, str | None]] = []
    cleared: list[str] = []
    legacy_unstarted: list[tuple[str, str]] = []

    class _FakeLW:
        async def handle_coordinator_wake_failure(
            self, task_id: str, *, error: str, wake_reason: str | None = None
        ) -> str:
            wake_failures.append((task_id, error, wake_reason))
            return "retry_scheduled"

        def clear_coordinator_retry(self, task_id: str) -> None:
            cleared.append(task_id)

    task_row = {
        "id": "task-emp-mgr-1",
        "status": "executing",
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:web:task-emp-mgr-1",
        "schedule_id": None,
    }
    monkeypatch.setattr(projects_mod, "current_live_workers", lambda: _FakeLW())
    monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value=task_row))
    monkeypatch.setattr(db_lw, "list_dispatches", AsyncMock(return_value=[{"id": "lw-1", "state": "idle"}]))

    fake_mgr = SimpleNamespace(_log="manager")
    env = MessageEnvelope.create(
        source=AgentAddress(agent_type="channel", agent_id="channel-web"),
        target=AgentAddress(agent_type="manager", agent_id="manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "worker done"},
        metadata={
            "task_id": "task-emp-mgr-1",
            "live_worker_wake": {"task_id": "task-emp-mgr-1", "reason": "worker_completed"},
        },
    )

    # 1. Failed wake routes to handle_coordinator_wake_failure even when dispatches exist.
    asyncio.run(
        ManagerAgent._maybe_settle_scheduled_employee_task(
            fake_mgr, env, failed_error="agy session setup timed out (TimeoutError)"
        )
    )
    assert wake_failures == [
        ("task-emp-mgr-1", "agy session setup timed out (TimeoutError)", "worker_completed")
    ]
    assert cleared == []

    # 2. Successful turn resets retry counter via clear_coordinator_retry.
    asyncio.run(
        ManagerAgent._maybe_settle_scheduled_employee_task(
            fake_mgr, env, response_text="Verified all worker outputs."
        )
    )
    assert cleared == ["task-emp-mgr-1"]

    # 3. Legacy stub without handle_coordinator_wake_failure falls back to handle_unstarted_coordinator_failure.
    class _LegacyLW:
        async def handle_unstarted_coordinator_failure(self, task_id: str, *, error: str) -> str:
            legacy_unstarted.append((task_id, error))
            return "retry_scheduled"

    monkeypatch.setattr(projects_mod, "current_live_workers", lambda: _LegacyLW())
    monkeypatch.setattr(db_lw, "list_dispatches", AsyncMock(return_value=[]))
    asyncio.run(
        ManagerAgent._maybe_settle_scheduled_employee_task(
            fake_mgr, env, failed_error="legacy startup error"
        )
    )
    assert legacy_unstarted == [("task-emp-mgr-1", "legacy startup error")]


def test_coordinator_wake_failure_coalesces_bursts_and_upgrades_full_requirement(
    tmp_path: Path, monkeypatch
):
    from looper.db import activity as db_activity, live_workers as db_lw, tasks as db_tasks

    bus = MessageBus(tmp_path)
    published = []
    orig_publish = bus.publish

    async def capture_publish(envelope):
        published.append(envelope)
        return await orig_publish(envelope)

    bus.publish = capture_publish  # type: ignore[method-assign]

    coord = live_workers.LiveWorkerPool(bus=bus)
    coord.unstarted_retry_delays = (0.04, 0.04)

    task_row = {
        "id": "task-burst-1",
        "project_id": "proj-1",
        "manager_id": "manager-bot",
        "title": "Burst triage",
        "requirement": "Full requirement needed after restart upgrade.",
        "work_dir": "/tmp/work",
        "status": "executing",
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:web:task-burst-1",
    }
    dispatches_state = [{"id": "lw-1", "state": "idle"}]
    gate = asyncio.Event()
    in_list = 0

    async def fake_get_task(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_get_task_coordinator(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_list_dispatches(task_id=None, **kwargs):
        nonlocal in_list
        in_list += 1
        if not gate.is_set():
            await gate.wait()
        return list(dispatches_state)

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_lw, "get_task_coordinator", fake_get_task_coordinator)
    monkeypatch.setattr(db_lw, "list_dispatches", fake_list_dispatches)
    monkeypatch.setattr(db_activity, "insert_activity", AsyncMock(return_value=1))

    async def scenario():
        # 1. Two concurrent failures coalesce onto 1 timer without burning attempt #2.
        t1 = asyncio.create_task(
            coord.handle_coordinator_wake_failure(
                task_row["id"], error="resident_busy 1", wake_reason="worker_completed"
            )
        )
        t2 = asyncio.create_task(
            coord.handle_coordinator_wake_failure(
                task_row["id"], error="resident_busy 2", wake_reason="worker_completed"
            )
        )
        await asyncio.sleep(0.01)
        gate.set()
        res1, res2 = await asyncio.gather(t1, t2)
        assert res1 == "retry_scheduled"
        assert res2 == "retry_scheduled"
        assert coord._unstarted_retry_attempts.get(task_row["id"]) == 1
        assert coord._coordinator_retry_full_req.get(task_row["id"]) is False
        assert task_row["id"] in coord._unstarted_retry_timers

        # 2. A restart failure while timer is armed upgrades full_requirement False -> True at same attempt.
        res3 = await coord.handle_coordinator_wake_failure(
            task_row["id"], error="resident_busy 3", wake_reason="restart"
        )
        assert res3 == "retry_scheduled"
        assert coord._unstarted_retry_attempts.get(task_row["id"]) == 1
        assert coord._coordinator_retry_full_req.get(task_row["id"]) is True

        await asyncio.sleep(0.1)
        assert len(published) == 1
        assert published[0].metadata["live_worker_wake"]["reason"] == "restart_retry"
        assert "Full requirement needed after restart upgrade." in published[0].payload["text"]

        # 3. Concurrent clear_coordinator_retry during DB await causes stale failure to return ignored (no zombie timer).
        gate.clear()
        stale_task = asyncio.create_task(
            coord.handle_coordinator_wake_failure(
                task_row["id"], error="stale error", wake_reason="worker_completed"
            )
        )
        await asyncio.sleep(0.01)
        coord.clear_coordinator_retry(task_row["id"])
        gate.set()
        assert await stale_task == "ignored"
        assert task_row["id"] not in coord._unstarted_retry_timers
        assert task_row["id"] not in coord._unstarted_retry_attempts

        await coord.stop_all()

    asyncio.run(scenario())


def test_coordinator_wake_retry_mid_flight_clear_prevents_stale_wake(
    tmp_path: Path, monkeypatch
):
    from looper.db import activity as db_activity, live_workers as db_lw, tasks as db_tasks

    bus = MessageBus(tmp_path)
    published = []
    orig_publish = bus.publish

    async def capture_publish(envelope):
        published.append(envelope)
        return await orig_publish(envelope)

    bus.publish = capture_publish  # type: ignore[method-assign]

    coord = live_workers.LiveWorkerPool(bus=bus)
    coord.unstarted_retry_delays = (0.02,)

    task_row = {
        "id": "task-midflight-1",
        "project_id": "proj-1",
        "manager_id": "manager-bot",
        "title": "Mid-flight cancel",
        "requirement": "Test cancel.",
        "work_dir": "/tmp/work",
        "status": "executing",
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:web:task-midflight-1",
    }
    dispatches_state = [{"id": "lw-1", "state": "idle"}]
    entered_fire_db = asyncio.Event()
    release_fire_db = asyncio.Event()
    list_calls = 0

    async def fake_get_task(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_get_task_coordinator(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_list_dispatches(task_id=None, **kwargs):
        nonlocal list_calls
        list_calls += 1
        if list_calls == 2:
            # Inside _fire_coordinator_wake_retry: pause so clear_coordinator_retry runs mid-flight.
            entered_fire_db.set()
            await release_fire_db.wait()
        return list(dispatches_state)

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_lw, "get_task_coordinator", fake_get_task_coordinator)
    monkeypatch.setattr(db_lw, "list_dispatches", fake_list_dispatches)
    monkeypatch.setattr(db_activity, "insert_activity", AsyncMock(return_value=1))

    async def scenario():
        res = await coord.handle_coordinator_wake_failure(
            task_row["id"], error="timeout", wake_reason="worker_completed"
        )
        assert res == "retry_scheduled"
        await asyncio.wait_for(entered_fire_db.wait(), timeout=2.0)
        assert task_row["id"] in coord._coordinator_retry_in_flight

        # Clear while _fire_coordinator_wake_retry is suspended mid-flight.
        coord.clear_coordinator_retry(task_row["id"])
        release_fire_db.set()
        await asyncio.sleep(0.05)

        assert published == []
        assert task_row["id"] not in coord._coordinator_retry_in_flight
        assert task_row["id"] not in coord._unstarted_retry_timers
        await coord.stop_all()

    asyncio.run(scenario())


def test_coordinator_wake_retry_publish_exception_advances_chain_and_settles_failed(
    tmp_path: Path, monkeypatch
):
    from looper.db import activity as db_activity, live_workers as db_lw, tasks as db_tasks

    bus = MessageBus(tmp_path)
    publish_attempts = 0

    async def failing_publish(_envelope):
        nonlocal publish_attempts
        publish_attempts += 1
        raise RuntimeError(f"bus down #{publish_attempts}")

    bus.publish = failing_publish  # type: ignore[method-assign]

    coord = live_workers.LiveWorkerPool(bus=bus)
    coord.unstarted_retry_delays = (0.02, 0.02)

    task_row = {
        "id": "task-pub-err-1",
        "project_id": "proj-1",
        "manager_id": "manager-bot",
        "title": "Publish exception recovery",
        "requirement": "Recover from bus failures.",
        "work_dir": "/tmp/work",
        "status": "executing",
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:web:task-pub-err-1",
    }
    dispatches_state: list[dict] = [{"id": "lw-1", "state": "idle"}]
    finished_calls: list[dict] = []
    finished_event = asyncio.Event()

    async def fake_get_task(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_get_task_coordinator(tid):
        return dict(task_row) if tid == task_row["id"] else None

    async def fake_list_dispatches(task_id=None, **kwargs):
        return list(dispatches_state)

    async def fake_finish_task(**kwargs):
        finished_calls.append(kwargs)
        task_row["status"] = kwargs["status"]
        finished_event.set()
        return {"ok": True}

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_lw, "get_task_coordinator", fake_get_task_coordinator)
    monkeypatch.setattr(db_lw, "list_dispatches", fake_list_dispatches)
    monkeypatch.setattr(db_activity, "insert_activity", AsyncMock(return_value=1))
    monkeypatch.setattr(coord, "finish_task", fake_finish_task)

    async def scenario():
        # 1. Post-worker retry chain advances on bus.publish exceptions and settles failed.
        res = await coord.handle_coordinator_wake_failure(
            task_row["id"], error="initial timeout", wake_reason="worker_completed"
        )
        assert res == "retry_scheduled"
        await asyncio.wait_for(finished_event.wait(), timeout=2.0)
        assert publish_attempts == 2
        assert len(finished_calls) == 1
        assert finished_calls[0]["status"] == "failed"
        assert "bus down #2" in finished_calls[0]["summary"]

        # 2. Unstarted retry chain also advances on bus.publish exceptions and settles failed.
        publish_attempts_before = publish_attempts
        task_row["status"] = "executing"
        dispatches_state.clear()
        finished_calls.clear()
        finished_event.clear()
        res_unstarted = await coord.handle_unstarted_coordinator_failure(
            task_row["id"], error="initial startup err"
        )
        assert res_unstarted == "retry_scheduled"
        await asyncio.wait_for(finished_event.wait(), timeout=2.0)
        assert publish_attempts - publish_attempts_before == 2
        assert len(finished_calls) == 1
        assert finished_calls[0]["status"] == "failed"
        assert "Coordinator failed to start after 3 attempts" in finished_calls[0]["summary"]

        await coord.stop_all()

    asyncio.run(scenario())


def test_manager_clears_coordinator_retry_on_asked_and_waiting_user(monkeypatch):
    from types import SimpleNamespace

    from looper.agents import projects as projects_mod
    from looper.agents.message import AgentAddress, MessageEnvelope, MessageType
    from looper.db import tasks as db_tasks

    cleared: list[str] = []
    finish_calls: list[dict] = []

    class _FakeLW:
        def clear_coordinator_retry(self, task_id: str) -> None:
            cleared.append(task_id)

        async def finish_task(self, **kwargs):
            finish_calls.append(kwargs)
            return {"ok": True}

    monkeypatch.setattr(projects_mod, "current_live_workers", lambda: _FakeLW())
    get_task_mock = AsyncMock(return_value={
        "id": "task-ask-1",
        "status": "waiting_user",
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:web:task-ask-1",
        "schedule_id": None,
    })
    monkeypatch.setattr(db_tasks, "get_task", get_task_mock)

    fake_mgr = SimpleNamespace(_log="manager")
    env = MessageEnvelope.create(
        source=AgentAddress(agent_type="channel", agent_id="channel-web"),
        target=AgentAddress(agent_type="manager", agent_id="manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "clarify"},
        metadata={
            "task_id": "task-ask-1",
            "live_worker_wake": {"task_id": "task-ask-1", "reason": "coordinator_retry"},
        },
    )

    # 1. asked=True on successful turn clears retries immediately without querying DB.
    asyncio.run(
        ManagerAgent._maybe_settle_scheduled_employee_task(
            fake_mgr, env, response_text="Please confirm?", asked=True
        )
    )
    assert cleared == ["task-ask-1"]
    assert get_task_mock.await_count == 0
    assert finish_calls == []

    # 2. asked=True with failed_error does NOT clear retries.
    cleared.clear()
    asyncio.run(
        ManagerAgent._maybe_settle_scheduled_employee_task(
            fake_mgr, env, failed_error="some error", asked=True
        )
    )
    assert cleared == []

    # 3. Successful turn when task transitioned to waiting_user / awaiting_budget clears retries.
    for non_exec_status in ("waiting_user", "awaiting_budget"):
        cleared.clear()
        get_task_mock.return_value = {
            "id": "task-ask-1",
            "status": non_exec_status,
            "coordinator_mode": "employee",
            "coordinator_session_key": "task:web:task-ask-1",
            "schedule_id": None,
        }
        asyncio.run(
            ManagerAgent._maybe_settle_scheduled_employee_task(
                fake_mgr, env, response_text="Paused pending input."
            )
        )
        assert cleared == ["task-ask-1"]
        assert finish_calls == []

    # 4. Failed turn when task is waiting_user does NOT clear retries.
    cleared.clear()
    asyncio.run(
        ManagerAgent._maybe_settle_scheduled_employee_task(
            fake_mgr, env, failed_error="transient error"
        )
    )
    assert cleared == []
