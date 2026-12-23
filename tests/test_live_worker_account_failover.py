"""Tests for Live Worker 3-tier account/auth failover, quarantine, and auto-offline."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from looper.agents.failures import FailureCause
from looper.agents.live_workers import (
    LiveWorkerPool,
    WorkerSessionSpec,
    _LiveHandle,
    _classify_live_auth_failure,
)
from looper.agents.runtimes.live_session import LiveTurnResult
from looper.db import activity as db_activity


@dataclass
class _FakePoolAccount:
    account_id: str
    provider_id: str
    label: str
    runtime_type: str = "agy"
    quota_group: str = "all"


@dataclass
class _FakeProfile:
    id: str
    name: str
    fallback_profile_id: str | None = None


@dataclass
class _FakeSettings:
    profile: _FakeProfile
    model: str = "test-model"
    pool_account: _FakePoolAccount | None = None


def test_classify_live_auth_failure_detects_login_and_rate_limit():
    f1 = _classify_live_auth_failure("AccountPoolError: pooled Agy credential file is missing for slot unified")
    assert f1 is not None and f1.cause is FailureCause.LOGIN

    f2 = _classify_live_auth_failure("unexpected status 401 Unauthorized: Missing bearer or basic authentication")
    assert f2 is not None and f2.cause is FailureCause.LOGIN

    f3 = _classify_live_auth_failure("HTTP 429 Too Many Requests: rateLimitExceeded")
    assert f3 is not None and f3.cause is FailureCause.RATE_LIMIT

    assert _classify_live_auth_failure("SyntaxError: invalid syntax in foo.py") is None
    assert _classify_live_auth_failure(None, None) is None


def test_live_worker_tier1_rotates_to_healthy_pooled_account_and_succeeds():
    async def _run():
        pool = LiveWorkerPool(idle_ttl_seconds=60)
        wakes: list[tuple[str, str, str]] = []

        async def fake_wake(task_id: str, *, reason: str = "room", summary: str = "") -> bool:
            wakes.append((task_id, reason, summary))
            return True

        pool.wake_coordinator = fake_wake  # type: ignore[method-assign]

        bad_acct = _FakePoolAccount("acct_bad", "prov-agy-login", "bad@example.com")
        good_acct = _FakePoolAccount("acct_good", "prov-agy-login", "good@example.com")
        settings = _FakeSettings(profile=_FakeProfile("prof-agy", "agy/model"), pool_account=bad_acct)
        spec = WorkerSessionSpec(
            dispatch_id="lw-t1",
            task_id="task-t1",
            seat_key="rev_1",
            role_kind="work",
            role_key="rev_1",
            work_dir="/tmp/ws",
            prompt_file=Path("/tmp/prompt.md"),
            prompt_signature="sig-1",
            profile_id="prof-agy",
            project_id="proj-1",
            resume_session_id=None,
        )

        bad_session = MagicMock()
        bad_session.can_steer = False
        bad_session.session_id = None
        bad_session.runtime_type = "agy"
        bad_session.stop = AsyncMock()
        bad_session.run_turn = AsyncMock(return_value=LiveTurnResult(
            outcome="failed",
            summary="AccountPoolError: pooled Agy credential file is missing for slot unified",
            error="pooled Agy credential file is missing for slot unified",
        ))

        good_session = MagicMock()
        good_session.can_steer = False
        good_session.session_id = "sess-good"
        good_session.runtime_type = "agy"
        good_session.run_turn = AsyncMock(return_value=LiveTurnResult(
            outcome="succeeded",
            summary="Review completed cleanly on healthy account.",
        ))

        pool._build_session = AsyncMock(return_value=good_session)  # type: ignore[method-assign]
        handle = _LiveHandle(
            dispatch_id="lw-t1",
            task_id="task-t1",
            project_id="proj-1",
            manager_id="manager",
            seat_key="rev_1",
            role_kind="work",
            role_key="rev_1",
            session=bad_session,
            prompt_signature="sig-1",
            run_id="run-1",
            work_dir="/tmp/ws",
            state="working",
            dispatch_kind="task",
            session_spec=spec,
            launch_settings=settings,
        )
        pool._handles["lw-t1"] = handle

        recorded: list[dict] = []

        async def fake_insert_activity(**kwargs):
            recorded.append(kwargs)
            return len(recorded)

        with (
            patch("looper.agents.live_workers.db_llm_records.start_record", new=AsyncMock(return_value=10)),
            patch("looper.agents.live_workers.db_llm_records.finish_record", new=AsyncMock()),
            patch("looper.agents.account_pool.handle_account_failure_and_next", new=AsyncMock(return_value=good_acct)) as fail_mock,
            patch("looper.agents.live_workers.db_live_workers.get_dispatch", new=AsyncMock(return_value={
                "id": "lw-t1", "task_id": "task-t1", "turn_count": 0, "state": "working",
                "seat_key": "rev_1", "role_kind": "work",
            })),
            patch("looper.agents.live_workers.db_live_workers.update_dispatch", new=AsyncMock(return_value={
                "id": "lw-t1", "task_id": "task-t1", "manager_id": "manager", "work_dir": "/tmp/ws",
                "state": "idle", "seat_key": "rev_1", "role_kind": "work",
            })),
            patch("looper.agents.live_workers.db_live_workers.list_dispatches", new=AsyncMock(return_value=[])),
            patch("looper.db.activity.insert_activity", new=AsyncMock(side_effect=fake_insert_activity)),
        ):
            await pool._run_turn_loop(handle, "Review PR", 1)
            await asyncio.sleep(0.05)

        fail_mock.assert_awaited_once()
        bad_session.stop.assert_awaited_once()
        good_session.run_turn.assert_awaited_once()
        assert handle.state == "idle"
        assert handle.launch_settings.pool_account == good_acct
        assert any("account failover" in (r["summary"] or "") for r in recorded)
        assert len(wakes) == 1 and wakes[0][1] == "worker_completed"

    asyncio.run(_run())


def test_live_worker_tier2_falls_back_to_configured_backup_profile():
    async def _run():
        pool = LiveWorkerPool(idle_ttl_seconds=60)
        pool.wake_coordinator = AsyncMock(return_value=True)  # type: ignore[method-assign]

        bad_acct = _FakePoolAccount("acct_only", "prov-codex-login", "codex@example.com", runtime_type="codex")
        settings = _FakeSettings(
            profile=_FakeProfile("prof-codex", "codex/high", fallback_profile_id="prof-grok"),
            pool_account=bad_acct,
        )
        fallback_settings_obj = _FakeSettings(
            profile=_FakeProfile("prof-grok", "grok/high", fallback_profile_id=None),
            pool_account=None,
        )
        spec = WorkerSessionSpec(
            dispatch_id="lw-t2",
            task_id="task-t2",
            seat_key="rev_2",
            role_kind="work",
            role_key="rev_2",
            work_dir="/tmp/ws",
            prompt_file=Path("/tmp/prompt.md"),
            prompt_signature="sig-2",
            profile_id="prof-codex",
            project_id="proj-1",
            resume_session_id=None,
        )

        bad_session = MagicMock()
        bad_session.can_steer = False
        bad_session.session_id = None
        bad_session.runtime_type = "codex"
        bad_session.stop = AsyncMock()
        bad_session.run_turn = AsyncMock(return_value=LiveTurnResult(
            outcome="failed",
            summary="",
            error="unexpected status 401 Unauthorized: Missing bearer",
        ))

        fb_session = MagicMock()
        fb_session.can_steer = False
        fb_session.session_id = "sess-fb"
        fb_session.runtime_type = "grok"
        fb_session.run_turn = AsyncMock(return_value=LiveTurnResult(
            outcome="succeeded",
            summary="Completed on fallback profile.",
        ))

        pool._build_session = AsyncMock(return_value=fb_session)  # type: ignore[method-assign]
        handle = _LiveHandle(
            dispatch_id="lw-t2",
            task_id="task-t2",
            project_id="proj-1",
            manager_id="manager",
            seat_key="rev_2",
            role_kind="work",
            role_key="rev_2",
            session=bad_session,
            prompt_signature="sig-2",
            run_id="run-2",
            work_dir="/tmp/ws",
            state="working",
            dispatch_kind="task",
            session_spec=spec,
            launch_settings=settings,
        )
        pool._handles["lw-t2"] = handle

        recorded: list[dict] = []

        async def fake_insert_activity(**kwargs):
            recorded.append(kwargs)
            return len(recorded)

        with (
            patch("looper.agents.live_workers.db_llm_records.start_record", new=AsyncMock(return_value=11)),
            patch("looper.agents.live_workers.db_llm_records.finish_record", new=AsyncMock()),
            patch("looper.agents.account_pool.handle_account_failure_and_next", new=AsyncMock(return_value=None)),
            patch("looper.agents.live_workers.agent_settings.fallback_settings", new=AsyncMock(return_value=fallback_settings_obj)),
            patch("looper.agents.live_workers.db_live_workers.get_dispatch", new=AsyncMock(return_value={
                "id": "lw-t2", "task_id": "task-t2", "turn_count": 0, "state": "working",
                "seat_key": "rev_2", "role_kind": "work",
            })),
            patch("looper.agents.live_workers.db_live_workers.update_dispatch", new=AsyncMock(return_value={
                "id": "lw-t2", "task_id": "task-t2", "manager_id": "manager", "work_dir": "/tmp/ws",
                "state": "idle", "seat_key": "rev_2", "role_kind": "work",
            })) as upd_mock,
            patch("looper.agents.live_workers.db_live_workers.list_dispatches", new=AsyncMock(return_value=[])),
            patch("looper.db.activity.insert_activity", new=AsyncMock(side_effect=fake_insert_activity)),
        ):
            await pool._run_turn_loop(handle, "Review PR", 1)
            await asyncio.sleep(0.05)

        fb_session.run_turn.assert_awaited_once()
        assert handle.state == "idle"
        assert handle.launch_settings.profile.id == "prof-grok"
        assert any(call.args[1].get("profile_id") == "prof-grok" for call in upd_mock.await_args_list)
        assert any("profile fallback" in (r["summary"] or "") for r in recorded)

    asyncio.run(_run())


def test_live_worker_tier3_takes_seat_offline_and_instructs_coordinator_when_no_backup():
    async def _run():
        pool = LiveWorkerPool(idle_ttl_seconds=60)
        wakes: list[tuple[str, str, str]] = []

        async def fake_wake(task_id: str, *, reason: str = "room", summary: str = "") -> bool:
            wakes.append((task_id, reason, summary))
            return True

        pool.wake_coordinator = fake_wake  # type: ignore[method-assign]
        pool._release_handle = AsyncMock()  # type: ignore[method-assign]

        bad_acct = _FakePoolAccount("acct_dead", "prov-codex-login", "dead@example.com", runtime_type="codex")
        settings = _FakeSettings(profile=_FakeProfile("prof-codex", "codex/high", fallback_profile_id=None), pool_account=bad_acct)
        spec = WorkerSessionSpec(
            dispatch_id="lw-t3",
            task_id="task-t3",
            seat_key="rev_2",
            role_kind="work",
            role_key="rev_2",
            work_dir="/tmp/ws",
            prompt_file=Path("/tmp/prompt.md"),
            prompt_signature="sig-3",
            profile_id="prof-codex",
            project_id="proj-1",
            resume_session_id=None,
        )

        bad_session = MagicMock()
        bad_session.can_steer = False
        bad_session.session_id = None
        bad_session.runtime_type = "codex"
        bad_session.run_turn = AsyncMock(return_value=LiveTurnResult(
            outcome="failed",
            summary="",
            error="unexpected status 401 Unauthorized: Missing bearer or basic authentication",
        ))

        handle = _LiveHandle(
            dispatch_id="lw-t3",
            task_id="task-t3",
            project_id="proj-1",
            manager_id="manager",
            seat_key="rev_2",
            role_kind="work",
            role_key="rev_2",
            session=bad_session,
            prompt_signature="sig-3",
            run_id="run-3",
            work_dir="/tmp/ws",
            state="working",
            dispatch_kind="task",
            session_spec=spec,
            launch_settings=settings,
        )
        pool._handles["lw-t3"] = handle

        recorded: list[dict] = []

        async def fake_insert_activity(**kwargs):
            recorded.append(kwargs)
            return len(recorded)

        with (
            patch("looper.agents.live_workers.db_llm_records.start_record", new=AsyncMock(return_value=12)),
            patch("looper.agents.live_workers.db_llm_records.finish_record", new=AsyncMock()),
            patch("looper.agents.account_pool.handle_account_failure_and_next", new=AsyncMock(return_value=None)) as fail_mock,
            patch("looper.agents.live_workers.db_live_workers.get_dispatch", new=AsyncMock(return_value={
                "id": "lw-t3", "task_id": "task-t3", "turn_count": 0, "state": "working",
                "seat_key": "rev_2", "role_kind": "work",
            })),
            patch("looper.agents.live_workers.db_live_workers.update_dispatch", new=AsyncMock(return_value={
                "id": "lw-t3", "task_id": "task-t3", "manager_id": "manager", "work_dir": "/tmp/ws",
                "state": "released", "seat_key": "rev_2", "role_kind": "work",
            })) as upd_mock,
            patch("looper.db.activity.insert_activity", new=AsyncMock(side_effect=fake_insert_activity)),
        ):
            await pool._run_turn_loop(handle, "Review PR", 1)
            await asyncio.sleep(0.05)

        fail_mock.assert_awaited_once()
        assert handle.state == "released"
        assert upd_mock.await_args.args[1]["state"] == "released"
        assert upd_mock.await_args.args[1]["last_outcome"] == "failed"
        assert len(recorded) == 1
        assert recorded[0]["kind"] == "error"
        assert recorded[0]["category"] == db_activity.ActivityCategory.STEP_FAILED
        assert "taken offline (auth unavailable)" in recorded[0]["summary"]
        assert len(wakes) == 1
        assert wakes[0][1] == "worker_auth_offline"
        assert "Do NOT retry this profile" in wakes[0][2]
        assert "replacement worker" in wakes[0][2]

    asyncio.run(_run())


def test_restart_and_stop_workers_clean_up_lingering_coordinator_and_in_memory_handles():
    from looper.agents import projects
    from looper.agents.message import channel_address

    async def _run():
        stopper = AsyncMock(return_value=True)
        lw = LiveWorkerPool()
        lw.coordinator_stopper = stopper
        # Simulate an in-memory orphan worker handle whose DB row is already not in active states.
        orphan_session = MagicMock()
        orphan_session.stop = AsyncMock()
        lw._handles["lw-orphan"] = _LiveHandle(
            dispatch_id="lw-orphan",
            task_id="task-rst1",
            project_id="proj-1",
            manager_id="manager",
            seat_key="rev_orphan",
            role_kind="work",
            role_key="rev_orphan",
            session=orphan_session,
            prompt_signature="sig-o",
            run_id="run-o",
            work_dir="/tmp/ws",
            state="working",
            dispatch_kind="task",
        )
        lw._operator_wake_notes["task-rst1"] = ["stale wake"]

        task_row = {
            "id": "task-rst1",
            "status": "stopped",
            "coordinator_mode": "employee",
            "coordinator_session_key": "task:web:task-rst1",
            "manager_id": "manager",
            "work_dir": "/tmp/ws",
            "title": "Restart test",
            "requirement": "Check",
            "run_no": 1,
        }
        published = []
        bus = SimpleNamespace(
            has_pending_task_start=MagicMock(return_value=False),
            publish=AsyncMock(side_effect=lambda env: published.append(env)),
        )

        with (
            patch("looper.agents.projects.db_tasks.get_task", new=AsyncMock(return_value=task_row)),
            patch("looper.agents.projects.db_tasks.reset_task_for_restart", new=AsyncMock(return_value=True)),
            patch("looper.agents.live_workers.db_live_workers.list_dispatches", new=AsyncMock(return_value=[])),
            patch("looper.agents.live_workers.db_live_workers.update_dispatch", new=AsyncMock(return_value={
                "id": "lw-orphan", "task_id": "task-rst1", "manager_id": "manager", "work_dir": "/tmp/ws",
                "state": "released", "seat_key": "rev_orphan", "role_kind": "work",
            })),
            patch("looper.db.activity.insert_activity", new=AsyncMock(return_value=1)),
        ):
            await projects.control_task(
                "task-rst1",
                "restart",
                bus,
                channel_address("web", "channel-web"),
                live_workers=lw,
            )

        stopper.assert_awaited_once_with("manager", "task:web:task-rst1", via="task_restart")
        orphan_session.stop.assert_awaited_once()
        assert "lw-orphan" not in lw._handles
        assert "task-rst1" not in lw._operator_wake_notes
        assert len(published) == 1
        assert published[0].metadata["live_worker_wake"]["reason"] == "restart"

    asyncio.run(_run())
