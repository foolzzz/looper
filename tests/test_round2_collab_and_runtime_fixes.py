"""Regression tests for round-2 collaboration, scheduling, room, consensus, and runtime fixes."""

from __future__ import annotations

import asyncio
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import (
    api_v1,
    digital_employee_daemon,
    live_workers as live_workers_mod,
    projects as projects_mod,
    room as room_mod,
    serve as serve_mod,
)
from looper.agents.http_server import AgentHTTPServer
from looper.agents.live_workers import LiveWorkerPool
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType
from looper.agents.runtimes.acp_resident import _tool_input_mapping
from looper.agents.runtimes.grok_acp import AcpGrok
from looper.agents.tiers.manager import ManagerAgent
from looper.agents.tiers.manager_routing import _can_evict_idle_acp
from looper.db import (
    live_workers as db_live_workers,
    profile_registry,
    projects as db_projects,
    room as db_room,
    tasks as db_tasks,
)
from tests.db_support import DSN, run_db

pytestmark_db = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


class _StubBroadcaster:
    def publish(self, topic: str, data: dict, **kwargs) -> None:
        return None

    def publish_topic(self, topic: str, data: dict, **kwargs) -> None:
        return None


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytestmark_db
def test_worker_done_mirrors_to_room_and_lead_can_resolve_non_question_notice_in_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check(pool) -> None:
        proj = await db_projects.create_project(name="room-check", work_dir=str(tmp_path), pool=pool)
        tid = "task-room-check-1"
        await db_tasks.create_task(
            task_id=tid,
            project_id=proj["id"],
            requirement="Collaborate cleanly",
            work_dir=str(tmp_path),
            title="Collaborate cleanly",
            status="executing",
            pool=pool,
        )
        await db_live_workers.set_task_coordinator(
            tid,
            coordinator_mode="employee",
            coordinator_session_key=f"task:web:{tid}",
            pool=pool,
        )
        bus = SimpleNamespace(publish=AsyncMock())
        room_svc = room_mod.RoomService(
            bus=bus,
            worker_pool=SimpleNamespace(runs_for=lambda _tid: [], remind=AsyncMock(return_value=False)),
            broadcaster=_StubBroadcaster(),
        )
        lw_pool = LiveWorkerPool(runtime_root=tmp_path / "rt", bus=bus, room=room_svc, broadcaster=_StubBroadcaster())
        room_svc.live_workers_provider = lw_pool.room_members

        await db_live_workers.upsert_dispatch(
            {
                "id": "lw-backend-1",
                "task_id": tid,
                "manager_id": "manager",
                "coordinator_session_key": f"task:web:{tid}",
                "seat_key": "backend",
                "role_key": "worker",
                "role_kind": "work",
                "title": "Backend",
                "spec": "Implement API endpoint",
                "worktree_mode": "shared",
                "work_dir": str(tmp_path),
                "state": "idle",
            },
            pool=pool,
        )
        await db_live_workers.upsert_dispatch(
            {
                "id": "lw-rev-1",
                "task_id": tid,
                "manager_id": "manager",
                "coordinator_session_key": f"task:web:{tid}",
                "seat_key": "reviewer@review",
                "role_key": "reviewer",
                "role_kind": "review",
                "review_mode": "async",
                "title": "Reviewer",
                "spec": "Review backend changes",
                "worktree_mode": "shared",
                "work_dir": str(tmp_path),
                "state": "idle",
            },
            pool=pool,
        )

        # 1. Worker and reviewer done reports must persist into room_messages without via CHECK violation.
        await lw_pool.record_worker_done(
            task_id=tid,
            seat_key="backend",
            outcome="succeeded",
            summary="API endpoint implemented",
            files_modified=["api.py"],
        )
        await lw_pool.record_worker_done(
            task_id=tid,
            seat_key="reviewer@review",
            outcome="succeeded",
            verdict="approved",
            target_seat="backend",
            summary="LGTM",
        )
        msgs = await db_room.messages(tid, pool=pool)
        assert any("[DONE · succeeded] API endpoint implemented" in m["body"] and m["via"] == "agent" for m in msgs)
        assert any("[REVIEW APPROVED] LGTM" in m["body"] and m["via"] == "agent" for m in msgs)

        # 2. Lead replying to a non-question circuit-breaker notice with @<seat_key> and resolved=False vs True.
        notice = await db_room.add(
            tid,
            sender_seat=room_mod.LOOPER,
            sender_kind=room_mod.MemberKind.LOOPER.value,
            kind=room_mod.MessageKind.NOTICE.value,
            body="Circuit breaker tripped on thread",
            audience=[room_mod.PLANNER, "backend"],
            via="looper",
            reason=room_mod.Reason.PING_PONG_CIRCUIT_BREAK.value,
            delivery_state="circuit_broken",
            assign_self_thread=True,
            pool=pool,
        )
        follow_up = await lw_pool.send_to_worker(
            task_id=tid,
            to="@backend",
            body="Share benchmark numbers before deciding.",
            kind="room",
            reply_to=int(notice["id"]),
            resolved=False,
        )
        assert follow_up["delivery_mode"] == "room_posted"
        assert follow_up["room_message"].get("resolved_by") is None
        notice_after_followup = await db_room.get(tid, int(notice["id"]), pool=pool)
        assert notice_after_followup is not None and notice_after_followup["resolved_by"] is None

        ruling = await lw_pool.send_to_worker(
            task_id=tid,
            to="@all",
            body="Use option A and proceed.",
            kind="room",
            reply_to=int(notice["id"]),
            resolved=True,
        )
        assert ruling["delivery_mode"] == "room_posted"
        assert ruling["room_message"]["resolved_by"] == "coordinator"
        notice_after_ruling = await db_room.get(tid, int(notice["id"]), pool=pool)
        assert notice_after_ruling is not None and notice_after_ruling["resolved_by"] == "coordinator"

    run_db(check, monkeypatch)


@pytestmark_db
def test_consensus_blocks_failed_and_working_seats_and_finish_checks_worktree_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check(pool) -> None:
        root_repo = tmp_path / "repo"
        root_sha = _init_git_repo(root_repo)
        wt_dir = tmp_path / "wt-work"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "seat-work", str(wt_dir), "HEAD"], cwd=root_repo, check=True)
        (wt_dir / "feature.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "feature.py"], cwd=wt_dir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat"], cwd=wt_dir, check=True)
        wt_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=wt_dir, check=True, capture_output=True, text=True,
        ).stdout.strip()
        assert wt_sha != root_sha

        proj = await db_projects.create_project(name="consensus-wt", work_dir=str(root_repo), pool=pool)
        tid = "task-consensus-wt-1"
        await db_tasks.create_task(
            task_id=tid,
            project_id=proj["id"],
            requirement="Finish worktree task",
            work_dir=str(root_repo),
            title="Finish worktree task",
            status="executing",
            pool=pool,
        )
        await db_live_workers.set_task_coordinator(
            tid, coordinator_mode="employee", coordinator_session_key=f"task:web:{tid}", pool=pool,
        )
        lw_pool = LiveWorkerPool(runtime_root=tmp_path / "rt", broadcaster=_StubBroadcaster())

        # Failed worker on turn 1 must NEVER report ready=True.
        await db_live_workers.upsert_dispatch(
            {
                "id": "lw-w1",
                "task_id": tid,
                "manager_id": "manager",
                "coordinator_session_key": f"task:web:{tid}",
                "seat_key": "coder",
                "role_key": "worker",
                "role_kind": "work",
                "title": "Coder",
                "spec": "Implement feature in worktree",
                "work_dir": str(wt_dir),
                "worktree_mode": "worktree",
                "workspace_id": str(root_repo),
                "state": "failed",
                "turn_count": 1,
                "last_outcome": "failed",
            },
            pool=pool,
        )
        c_failed = await lw_pool.consensus_status(tid)
        assert c_failed["ready"] is False
        blocked_failed = await lw_pool.finish_task(task_id=tid, status="completed", summary="premature")
        assert blocked_failed["status"] == "consensus_pending"
        assert blocked_failed["finish_blocked_by_consensus"] is True

        # Working seat must block finish_task(status="completed") unless override_consensus=True.
        await db_live_workers.update_dispatch("lw-w1", {"state": "working", "last_outcome": None}, pool=pool)
        blocked_working = await lw_pool.finish_task(task_id=tid, status="completed", summary="still running")
        assert blocked_working["status"] == "consensus_pending"
        assert blocked_working["finish_blocked_by_consensus"] is True

        # Once coder succeeds in worktree and async reviewer approves wt_sha (while root_repo stays at root_sha),
        # finish_task must compare against wt_dir HEAD and complete cleanly (not stick in review_pending).
        await db_live_workers.update_dispatch("lw-w1", {"state": "idle", "turn_count": 2, "last_outcome": "succeeded"}, pool=pool)
        await db_live_workers.upsert_dispatch(
            {
                "id": "lw-r1",
                "task_id": tid,
                "manager_id": "manager",
                "coordinator_session_key": f"task:web:{tid}",
                "seat_key": "reviewer@review",
                "role_key": "reviewer",
                "role_kind": "review",
                "review_mode": "async",
                "title": "Reviewer",
                "spec": "Review worktree commits",
                "work_dir": str(root_repo),
                "worktree_mode": "shared",
                "state": "idle",
            },
            pool=pool,
        )
        await lw_pool.record_worker_done(
            task_id=tid,
            seat_key="reviewer@review",
            outcome="succeeded",
            verdict="approved",
            target_seat="coder",
            summary="Worktree diff looks good",
        )
        rev_row = await db_live_workers.get_dispatch("lw-r1", pool=pool)
        assert rev_row is not None and rev_row["last_reviewed_sha"] == wt_sha

        finished = await lw_pool.finish_task(task_id=tid, status="completed", summary="Done")
        assert finished["status"] == "completed"
        assert finished["finish_blocked_by_review"] is False

    run_db(check, monkeypatch)


@pytestmark_db
def test_runtimes_in_use_ignores_ended_tasks_and_disabled_schedules(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.agent_settings import AgentType
    from looper.agents.profile_registry import BUILTIN_PROFILE

    roles = [role.value for role in AgentType]

    async def check(pool) -> None:
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, executable, capabilities, builtin) "
            "VALUES ('rt-codex', 'codex', 'codex', '', ARRAY['run'], true) ON CONFLICT DO NOTHING"
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "SELECT 'agent-codex', 'agent-codex', 'rt-codex', id FROM llm_models "
            "WHERE provider_id = 'prov-codex-login' LIMIT 1"
        )
        await pool.execute("INSERT INTO agent_setting_layers (scope, profile_id) VALUES ('system', 'agent-codex')")
        assert await profile_registry.runtime_types_in_use(BUILTIN_PROFILE.id, roles, pool=pool) == {"codex"}

        proj = await db_projects.create_project(name="hist-rt", work_dir="/tmp", pool=pool)
        await db_tasks.create_task(
            task_id="task-ended-claude",
            project_id=proj["id"],
            requirement="Historical task",
            work_dir="/tmp",
            title="Historical task",
            status="completed",
            pool=pool,
        )
        await pool.execute(
            "INSERT INTO task_profile_overrides (task_id, role, profile_id) VALUES ('task-ended-claude', 'worker', $1)",
            BUILTIN_PROFILE.id,
        )
        await pool.execute(
            "INSERT INTO schedules (id, project_id, name, cron, timezone, requirement, enabled) "
            "VALUES ('sched-off', $1, 'Disabled', '0 9 * * *', 'UTC', 'noop', false)",
            proj["id"],
        )
        await pool.execute(
            "INSERT INTO schedule_profile_overrides (schedule_id, role, profile_id) VALUES ('sched-off', 'worker', $1)",
            BUILTIN_PROFILE.id,
        )
        # Ended task + disabled schedule must NOT pull claude-code into runtimes_in_use.
        assert await profile_registry.runtime_types_in_use(BUILTIN_PROFILE.id, roles, pool=pool) == {"codex"}

        # An active task referencing claude-code MUST still count.
        await db_tasks.create_task(
            task_id="task-active-claude",
            project_id=proj["id"],
            requirement="Active task",
            work_dir="/tmp",
            title="Active task",
            status="executing",
            pool=pool,
        )
        await pool.execute(
            "INSERT INTO task_profile_overrides (task_id, role, profile_id) VALUES ('task-active-claude', 'worker', $1)",
            BUILTIN_PROFILE.id,
        )
        assert await profile_registry.runtime_types_in_use(BUILTIN_PROFILE.id, roles, pool=pool) == {"codex", "claude-code"}

    run_db(check, monkeypatch)


@pytestmark_db
def test_delete_task_releases_live_workers_before_db_cascade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def check(pool) -> None:
        proj = await db_projects.create_project(name="del-lw", work_dir=str(tmp_path), pool=pool)
        tid = "task-del-lw-1"
        await db_tasks.create_task(
            task_id=tid,
            project_id=proj["id"],
            requirement="Delete me",
            work_dir=str(tmp_path),
            title="Delete me",
            status="stopped",
            pool=pool,
        )
        await db_live_workers.upsert_dispatch(
            {
                "id": "lw-keep-1",
                "task_id": tid,
                "manager_id": "manager",
                "coordinator_session_key": f"task:web:{tid}",
                "seat_key": "coder",
                "role_key": "worker",
                "role_kind": "work",
                "title": "Coder",
                "spec": "Hold open seat before delete",
                "worktree_mode": "shared",
                "work_dir": str(tmp_path),
                "keep_open": True,
                "state": "idle",
            },
            pool=pool,
        )

        observed_counts: list[tuple[int, bool]] = []

        class _FakeLW:
            async def on_task_ended(self, task_id: str, *, include_keep_open: bool = False) -> None:
                rows = await db_live_workers.list_dispatches(task_id=task_id, pool=pool)
                observed_counts.append((len(rows), include_keep_open))

        monkeypatch.setattr(projects_mod, "current_live_workers", lambda: _FakeLW())
        res = await projects_mod.delete_task(tid, tmp_path / "rt")
        assert res == {"deleted": tid}
        # First call runs BEFORE db_tasks.delete_task cascade, seeing the dispatch with include_keep_open=True.
        assert observed_counts[0] == (1, True)

    run_db(check, monkeypatch)


def test_scheduled_employee_task_auto_settles_with_zero_workers_but_interactive_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finish_calls: list[dict] = []

    class _FakeLW:
        async def finish_task(self, **kwargs):
            finish_calls.append(kwargs)
            return {"status": kwargs["status"]}

    monkeypatch.setattr(projects_mod, "current_live_workers", lambda: _FakeLW())
    monkeypatch.setattr(db_live_workers, "list_dispatches", AsyncMock(return_value=[]))

    fake_mgr = SimpleNamespace(_log="manager")

    # 1. Scheduled employee task auto-completes when coordinator answers directly with 0 live workers.
    monkeypatch.setattr(
        db_tasks,
        "get_task",
        AsyncMock(return_value={
            "id": "task-sched-1",
            "status": "executing",
            "coordinator_mode": "employee",
            "coordinator_session_key": "schedule:sched-1",
            "schedule_id": "sched-1",
        }),
    )
    sched_env = MessageEnvelope.create(
        source=AgentAddress(agent_type="channel", agent_id="channel-web"),
        target=AgentAddress(agent_type="manager", agent_id="manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "morning"},
        metadata={"task_id": "task-sched-1", "live_worker_wake": {"task_id": "task-sched-1", "reason": "schedule_run"}},
    )
    asyncio.run(ManagerAgent._maybe_settle_scheduled_employee_task(fake_mgr, sched_env, response_text="Good morning!"))
    assert len(finish_calls) == 1
    assert finish_calls[0]["task_id"] == "task-sched-1"
    assert finish_calls[0]["status"] == "completed"
    assert finish_calls[0]["summary"] == "Good morning!"

    # 2. Scheduled employee task settles to failed on turn error.
    finish_calls.clear()
    asyncio.run(ManagerAgent._maybe_settle_scheduled_employee_task(fake_mgr, sched_env, failed_error="rate limit"))
    assert len(finish_calls) == 1
    assert finish_calls[0]["status"] == "failed"
    assert finish_calls[0]["override_consensus"] is True

    # 3. Interactive (non-scheduled) task is NOT auto-closed when coordinator replies in chat.
    finish_calls.clear()
    monkeypatch.setattr(
        db_tasks,
        "get_task",
        AsyncMock(return_value={
            "id": "task-interactive-1",
            "status": "executing",
            "coordinator_mode": "employee",
            "coordinator_session_key": "task:web:task-interactive-1",
            "schedule_id": None,
        }),
    )
    interactive_env = MessageEnvelope.create(
        source=AgentAddress(agent_type="channel", agent_id="channel-web"),
        target=AgentAddress(agent_type="manager", agent_id="manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "clarify"},
        metadata={"task_id": "task-interactive-1", "live_worker_wake": {"task_id": "task-interactive-1", "reason": "task_start"}},
    )
    asyncio.run(ManagerAgent._maybe_settle_scheduled_employee_task(fake_mgr, interactive_env, response_text="Which branch?"))
    assert finish_calls == []


def test_stop_coordinator_session_matches_raw_schedule_turn_token() -> None:
    from looper.agents.tiers.manager import StopResult

    stopped_ids: list[str] = []
    env = MessageEnvelope.create(
        source=AgentAddress(agent_type="channel", agent_id="channel-web"),
        target=AgentAddress(agent_type="manager", agent_id="manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "run", "channel_context": {"session_id": "schedule:sched-42", "task_id": "task-99"}},
        metadata={"target_session_key": "schedule:sched-42", "task_id": "task-99"},
    )
    tok = SimpleNamespace(message_id="msg-42", envelope=env, ops_turn=None, request_stop=lambda _via: True)

    async def _stop_turn(mid: str, *, via: str = "") -> StopResult:
        stopped_ids.append(mid)
        return StopResult.STOPPING

    fake_self = SimpleNamespace(
        _turns=SimpleNamespace(live=lambda: [tok]),
        _sessions={},
        _log="manager",
        ops=None,
        stop_turn=_stop_turn,
    )
    assert asyncio.run(ManagerAgent.stop_coordinator_session(fake_self, "schedule:sched-42", via="schedule_timeout")) is True
    assert stopped_ids == ["msg-42"]


def test_acp_tool_input_mapping_parses_json_string_raw_input() -> None:
    mapped = _tool_input_mapping({"rawInput": '{"ServerName": "looper", "ToolName": "looper_task_list"}'})
    assert mapped == {"ServerName": "looper", "ToolName": "looper_task_list"}
    assert _tool_input_mapping({"rawInput": "not json"}) is None


def test_v1_read_only_does_not_swallow_explicit_write_preview_operation() -> None:
    op = api_v1.find("POST", "/api/v1/intent_rules/preview")
    assert op is not None and op.risk == "write"
    assert AgentHTTPServer._is_v1_read_only("/api/v1/intent_rules/preview", op.operation_id, op) is False
    read_op = api_v1.find("POST", "/api/v1/attention/settings_get")
    assert AgentHTTPServer._is_v1_read_only("/api/v1/attention/settings_get", read_op.operation_id, read_op) is True


def test_digital_employee_daemon_deduplicates_unchanged_heartbeat_escalations(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    overdue_item = {
        "item_id": "led-1",
        "title": "Follow up",
        "status": "open",
        "manager_id": "manager",
        "created_at": (now - timedelta(hours=30)).isoformat(),
        "updated_at": (now - timedelta(hours=30)).isoformat(),
    }
    monkeypatch.setattr(digital_employee_daemon, "_active_manager_ids", AsyncMock(return_value=["manager"]))
    monkeypatch.setattr(digital_employee_daemon.db_ledger, "list_items", AsyncMock(return_value=([overdue_item], False)))
    record_mock = AsyncMock(return_value={"run_id": "hb-1"})
    monkeypatch.setattr(digital_employee_daemon.db_collab, "record_ledger_heartbeat_run", record_mock)

    daemon = digital_employee_daemon.DigitalEmployeeMaintenanceDaemon(heartbeat_interval=60.0, tidy_interval=99999.0)
    first = asyncio.run(daemon.run_if_due(mono_now=100.0, utc_now=now))
    second = asyncio.run(daemon.run_if_due(mono_now=200.0, utc_now=now + timedelta(minutes=15)))
    assert first["heartbeat"]["run_ids"] == ["hb-1"]
    assert second["heartbeat"]["run_ids"] == []
    assert second["heartbeat"]["managers"][0].get("suppressed") is True
    assert record_mock.await_count == 1


def test_server_restart_skips_waiting_user_and_overload_delays_employee_wakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = SimpleNamespace(publish=AsyncMock())
    lw = LiveWorkerPool(runtime_root=tmp_path, bus=bus)
    monkeypatch.setattr(
        live_workers_mod.db_live_workers,
        "get_task_coordinator",
        AsyncMock(return_value={"id": "t-wait", "status": "waiting_user", "coordinator_mode": "employee", "manager_id": "manager"}),
    )
    assert asyncio.run(lw.wake_coordinator("t-wait", reason="server_restart", summary="restarted")) is False
    assert bus.publish.await_count == 0

    woken: list[str] = []

    class _FakeLW:
        async def wake_coordinator(self, tid: str, *, reason: str = "room", summary: str = "") -> bool:
            woken.append(tid)
            return True

    async def _run_delayed() -> None:
        gate = asyncio.Event()
        left = serve_mod.LeftRunning(resumable=[], starting=[], employee=["t-emp-1"])
        router = SimpleNamespace(resume_tasks=AsyncMock(), start_tasks=AsyncMock())
        task = asyncio.create_task(
            serve_mod.carry_on_after_overload(
                router,
                left,
                wait=lambda: _wait(gate),
                live_workers=_FakeLW(),
            )
        )
        await asyncio.sleep(0.02)
        assert woken == []  # Must NOT wake while overload recovery wait is still pending!
        gate.set()
        await task
        assert woken == ["t-emp-1"]

    async def _wait(ev: asyncio.Event) -> tuple[float, bool]:
        await ev.wait()
        return (1.0, True)

    asyncio.run(_run_delayed())


def test_can_evict_idle_acp_guards_grok_inflight_fields() -> None:
    grok = object.__new__(AcpGrok)
    grok._fallback = False
    grok._command = ["grok", "acp"]
    grok._done = None
    grok._readying = False
    grok._prompt_id = None
    grok._pending = {}
    grok._interrupting = None
    grok._writing = None
    assert _can_evict_idle_acp(grok) is True

    grok._readying = True
    assert _can_evict_idle_acp(grok) is False
    grok._readying = False
    grok._writing = object()
    assert _can_evict_idle_acp(grok) is False
