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
