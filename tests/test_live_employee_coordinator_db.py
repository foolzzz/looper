"""Wave 2 acceptance tests: Digital Employee per-task coordinator, duplex LiveWorkerPool,
CodexAppServerSession, native agy acp mid-turn steering, 3-way looper_delegate,
optional async live reviewer with On/Off toggle, and /api/v1/live_workers/* API."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, employee_collab, live_workers as live_workers_mod, mobile_auth, session_routing
from looper.agents.live_workers import LiveWorkerPool, WorkerSessionSpec
from looper.agents.message import MessageEnvelope, MessageType, channel_address, manager_address
from looper.agents.ops import Call, ErrorCode, OpError, Turn
from looper.agents.ops import delegate as ops_delegate
from looper.agents.ops.room import RoomOps
from looper.agents.ops.service import MANAGER_TOOLS, ManagerOps, Platform
from looper.agents.room import MemberKind, RoomService, Seat
from looper.agents.runtimes import ADAPTERS
from looper.agents.runtimes.acp_resident import AcpResidentSession, AcpResidentSpec
from looper.agents.runtimes.agy import parse_resident_command as parse_agy_resident
from looper.agents.runtimes.channel import DeliveryResult
from looper.agents.runtimes.codex_steer import CodexAppServerSession
from looper.agents.runtimes.live_session import LiveTurnResult, ResidentFallbackLiveSession, build_live_session
from looper.agents.session_routing import SessionKind, parse_key_text, task_key
from looper.db import (
    connection,
    live_workers as db_live_workers,
    managers as db_managers,
    projects as db_projects,
    room as db_room,
    task_archive as db_task_archive,
    tasks as db_tasks,
)
from looper.db.migrations import live_employee_coordinator as migration_2760
from tests.db_support import DSN, fresh_connection, run_db
from tests.test_api_v1_auth import _bearer, _send, _serving
from tests.test_api_v1_chat_session_controls_db import _manager
from tests.test_operator_auth import TOKEN

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


class _FakeLiveSession:
    """Deterministic in-memory duplex LiveChatSession double for pool tests."""

    def __init__(
        self,
        spec: WorkerSessionSpec,
        *,
        runtime_type: str = "claude-code",
        transport_mode: str = "duplex_chat",
        can_steer: bool = True,
        gate: asyncio.Event | None = None,
    ) -> None:
        self.spec = spec
        self.runtime_type = runtime_type
        self.transport_mode = transport_mode
        self._can_steer = can_steer
        self._session_id = spec.resume_session_id or f"prov-{spec.seat_key}-{spec.dispatch_id[-4:]}"
        self.prompts: list[str] = []
        self.steers: list[str] = []
        self.interrupts = 0
        self.stopped = False
        self.gate = gate
        self.turn_started = asyncio.Event()

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def can_steer(self) -> bool:
        return self._can_steer

    async def start(self) -> None:
        return None

    async def run_turn(self, prompt: str, on_event) -> LiveTurnResult:
        self.prompts.append(prompt)
        self.turn_started.set()
        await on_event({"type": "assistant", "message": {"content": [{"type": "text", "text": f"handled: {prompt[:40]}"}]}})
        interrupted = False
        if self.gate is not None:
            await self.gate.wait()
            if self.interrupts > 0:
                interrupted = True
        turn_no = len(self.prompts)
        cached = 800 if turn_no > 1 else 0
        total = 1000
        return LiveTurnResult(
            outcome="succeeded",
            summary=f"done turn {turn_no} on {self.spec.seat_key}",
            session_id=self._session_id,
            cached_input_tokens=cached,
            total_input_tokens=total,
            interrupted=interrupted,
            files_modified=[f"src/{self.spec.seat_key}.py"],
        )

    async def steer(self, text: str) -> DeliveryResult:
        if not self._can_steer:
            return DeliveryResult.REJECTED
        self.steers.append(text)
        return DeliveryResult.ACCEPTED

    async def interrupt(self) -> bool:
        self.interrupts += 1
        if self.gate is not None:
            self.gate.set()
        return True

    async def stop(self) -> None:
        self.stopped = True
        if self.gate is not None:
            self.gate.set()


async def _wait_for_state(dispatch_id: str, expected: str | set[str], *, timeout: float = 5.0) -> dict:
    from tests.time_scale_support import time_scale

    wanted = {expected} if isinstance(expected, str) else set(expected)
    deadline = asyncio.get_running_loop().time() + timeout * time_scale()
    while asyncio.get_running_loop().time() < deadline:
        row = await db_live_workers.get_dispatch(dispatch_id)
        if row is not None and row["state"] in wanted:
            return row
        await asyncio.sleep(0.02)
    raise AssertionError(f"dispatch {dispatch_id} did not reach {wanted}; last={await db_live_workers.get_dispatch(dispatch_id)}")


def _init_git_repo(repo_dir: Path) -> Path:
    """Create a real minimal git repository with one commit for worktree tests."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo_dir)], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test User"], check=True)
    (repo_dir / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "initial"], check=True)
    return repo_dir


# --- 1. Migration 2760 apply & rollback ---


def test_migration_2760_apply_idempotent_and_rollback():
    async def check():
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            assert not await migration_2760.pending(conn)
            assert await conn.fetchval("SELECT to_regclass('live_worker_dispatches') IS NOT NULL")
            # manager_sessions accepts kind='task'
            await conn.execute(
                "INSERT INTO manager_sessions (manager_id, session_key, kind, channel_id, chat) "
                "VALUES ('manager', 'task:web:t-check-1', 'task', 'web', 't-check-1')"
            )
            # Rollback cleanly removes added objects (unwind dependent 2770 first when present)
            from looper.db.migrations import autonomous_room_and_specialists as migration_2770

            await conn.execute(migration_2770.rollback_ddl)
            await conn.execute(migration_2760.rollback_ddl)
            assert not await conn.fetchval("SELECT to_regclass('live_worker_dispatches') IS NOT NULL")
            assert await migration_2760.pending(conn)
            # Re-apply restores them cleanly
            did_work = await migration_2760.apply(conn, sql="", state="")
            assert did_work is True
            assert not await migration_2760.pending(conn)

    asyncio.run(check())


# --- 2. SessionKind.TASK fail-closed + routing + dynamic coordinator tools ---


def test_task_session_routing_and_dynamic_tool_mounting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def check(pool):
        # Fail-closed text parsing & path-traversal rejection in TASK_THREAD
        with pytest.raises(ValueError, match="never parsed"):
            parse_key_text("task:web:task-abc")
        for bad_tid in (".", "..", ".hidden", "../escape", "a/b"):
            with pytest.raises(ValueError):
                task_key(bad_tid)

        proj = await db_projects.create_project(name="route-proj", work_dir=str(tmp_path))
        async with pool.acquire() as conn:
            await db_managers.insert_manager(
                {
                    "id": "manager-other",
                    "name": "Other Lead",
                    "description": "Other employee",
                    "system_prompt": "Other prompt",
                    "tools": "all",
                    "task_scope": "all",
                    "task_policy": "free",
                    "enabled": True,
                },
                conn=conn,
            )
        # Seed owned employee task, planner task, and another employee's task
        owned_tid = "task-owned-1"
        await db_tasks.create_task(
            task_id=owned_tid,
            project_id=proj["id"],
            requirement="Owned employee task",
            work_dir=str(tmp_path),
            title="Owned employee task",
            manager_id="manager",
        )
        await db_live_workers.set_task_coordinator(
            owned_tid,
            coordinator_mode="employee",
            coordinator_session_key=f"task:web:{owned_tid}",
        )
        planner_tid = "task-planner-1"
        await db_tasks.create_task(
            task_id=planner_tid,
            project_id=proj["id"],
            requirement="Planner task",
            work_dir=str(tmp_path),
            title="Planner task",
            manager_id="manager",
        )
        other_tid = "task-other-1"
        await db_tasks.create_task(
            task_id=other_tid,
            project_id=proj["id"],
            requirement="Other employee task",
            work_dir=str(tmp_path),
            title="Other employee task",
            manager_id="manager-other",
        )
        await db_live_workers.set_task_coordinator(
            other_tid,
            coordinator_mode="employee",
            coordinator_session_key=f"task:web:{other_tid}",
        )

        mgr = _manager(tmp_path, monkeypatch)
        ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1")
        mgr.ops = ops

        # Unbound task key fails closed to non-main
        assert ops.route_of(f"task:web:{owned_tid}").kind is SessionKind.DM

        # Non-existent, planner-mode, and foreign-owned task sessions are refused by _task_session!
        for rejected_tid in ("does-not-exist", planner_tid, other_tid):
            bad_env = MessageEnvelope.create(
                source=channel_address("web", "channel-web"),
                target=manager_address("manager"),
                message_type=MessageType.USER_MESSAGE,
                payload={"text": "Unauthorized task route"},
                metadata={"target_session_key": f"task:web:{rejected_tid}"},
            )
            assert await mgr._router._task_session(bad_env) is None
            assert ops.route_of(f"task:web:{rejected_tid}").kind is SessionKind.DM

        # SessionRouter.target routes owned employee target_session_key directly to task:web:<task_id>
        env = MessageEnvelope.create(
            source=channel_address("web", "channel-web"),
            target=manager_address("manager"),
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "Coordinate workers"},
            metadata={"target_session_key": f"task:web:{owned_tid}"},
        )
        sess = await mgr._router.target(env)
        assert sess is not None and sess.key == f"task:web:{owned_tid}"
        assert sess.route == task_key(owned_tid)
        assert ops.route_of(f"task:web:{owned_tid}") == task_key(owned_tid)

        # Static MANAGER_TOOLS unchanged; baseline off mounts none on main; task session mounts all 6!
        assert "looper_worker_start" not in {t.name for t in MANAGER_TOOLS}
        main_scope = await ops._with_live_worker_tools(await ops.current_scope(), session_key="main")
        assert "looper_worker_start" not in main_scope.tools
        task_scope = await ops._with_live_worker_tools(await ops.current_scope(), session_key=f"task:web:{owned_tid}")
        assert {
            "looper_worker_start",
            "looper_worker_send",
            "looper_worker_list",
            "looper_worker_read",
            "looper_worker_stop",
            "looper_task_finish",
        } <= set(task_scope.tools)

    run_db(check, monkeypatch, timeout=60)


# --- 3. Duplex LiveWorkerPool: 0-extra-turn start, reuse, steer, interrupt, LRU + resume, owned_paths conflict ---


def test_live_worker_pool_lifecycle_reuse_steer_lru_and_owned_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def check(pool):
        repo_dir = _init_git_repo(tmp_path / "repo")
        proj = await db_projects.create_project(name="live-proj", work_dir=str(repo_dir))
        proj_id = proj["id"]
        sessions: list[_FakeLiveSession] = []
        gates: dict[str, asyncio.Event] = {}

        def _factory(spec: WorkerSessionSpec) -> _FakeLiveSession:
            gate = gates.get(spec.seat_key)
            s = _FakeLiveSession(
                spec,
                transport_mode="per_turn_fallback" if spec.seat_key == "fallback@s" else "duplex_chat",
                can_steer=(spec.seat_key != "fallback@s"),
                gate=gate,
            )
            sessions.append(s)
            return s

        room_service = RoomService(bus=None, worker_pool=None)
        room_ops = RoomOps(room_service, url="http://127.0.0.1:1", runtime_root=tmp_path)
        lw_pool = LiveWorkerPool(
            runtime_root=tmp_path,
            room=room_service,
            room_ops=room_ops,
            session_factory=_factory,
            max_idle_override=1,
            idle_ttl_seconds=600,
        )
        room_ops.live_workers = lw_pool

        try:
            # Reject invalid seat_key (path traversal) and non-existent work_dir early
            with pytest.raises(OpError) as bad_seat:
                await lw_pool.start_workers(
                    title="Bad seat",
                    project=proj_id,
                    workers=[{"seat_key": "../evil", "spec": "Should fail"}],
                )
            assert bad_seat.value.code is ErrorCode.INVALID

            with pytest.raises(OpError) as bad_dir:
                await lw_pool.start_workers(
                    title="Bad work_dir",
                    work_dir=str(tmp_path / "does-not-exist"),
                    workers=[{"seat_key": "ok@w1", "spec": "Should fail"}],
                )
            assert bad_dir.value.code is ErrorCode.INVALID_PATH

            # Non-git directory refuses worktree_mode='worktree' with INVALID
            non_git_dir = tmp_path / "non-git"
            non_git_dir.mkdir()
            with pytest.raises(OpError) as non_git_exc:
                await lw_pool.start_workers(
                    title="Non-git worktree",
                    work_dir=str(non_git_dir),
                    workers=[{"seat_key": "wt@bad", "worktree_mode": "worktree", "spec": "Needs git"}],
                )
            assert non_git_exc.value.code is ErrorCode.INVALID

            # 1) Start without task_id -> atomically creates employee task without Planner, review_enabled defaults False
            started = await lw_pool.start_workers(
                title="Implement auth",
                project=proj_id,
                workers=[
                    {"seat_key": "backend@w1", "role_key": "backend", "spec": "Build login", "owned_paths": ["looper/auth"]},
                ],
            )
            tid = started["task_id"]
            assert started["coordinator_session_key"] == f"task:web:{tid}"
            assert len(started["workers"]) == 1  # NO auto-spawned reviewer when review_enabled is default False!
            w1 = started["workers"][0]
            assert w1["reused"] is False
            did1 = w1["dispatch_id"]
            row1 = await _wait_for_state(did1, "idle")
            sig1 = row1["prompt_signature"]
            assert row1["turn_count"] == 1
            assert row1["provider_session_id"]

            # 2) Shared owned_paths mutual exclusion: overlapping, glob overlap, traversal, and empty rejected!
            for bad_path in ("../secret", "..", "looper/../auth", "*", "**"):
                with pytest.raises(OpError) as trav_exc:
                    await lw_pool.start_workers(
                        task_id=tid,
                        workers=[{"seat_key": "backend@badpath", "spec": "Bad path", "owned_paths": [bad_path]}],
                    )
                assert trav_exc.value.code is ErrorCode.INVALID

            with pytest.raises(OpError) as overlap_exc:
                await lw_pool.start_workers(
                    task_id=tid,
                    workers=[{"seat_key": "backend@w2", "spec": "Touch auth", "owned_paths": ["looper/auth/token.py"]}],
                )
            assert overlap_exc.value.code is ErrorCode.CONFLICT

            with pytest.raises(OpError) as glob_overlap_exc:
                await lw_pool.start_workers(
                    task_id=tid,
                    workers=[{"seat_key": "backend@w2", "spec": "Glob auth", "owned_paths": ["looper/auth/*"]}],
                )
            assert glob_overlap_exc.value.code is ErrorCode.CONFLICT

            with pytest.raises(OpError) as empty_exc:
                await lw_pool.start_workers(
                    task_id=tid,
                    workers=[{"seat_key": "backend@w2", "spec": "Touch anything", "owned_paths": []}],
                )
            assert empty_exc.value.code is ErrorCode.CONFLICT

            # 3) Reuse idle seat -> 0ms warm turn, prompt_signature preserved, cache_hit_ratio > 0
            reused = await lw_pool.start_workers(
                task_id=tid,
                workers=[{"seat_key": "backend@w1", "spec": "Add refresh token"}],
            )
            assert reused["workers"][0]["reused"] is True
            row1_t2 = await _wait_for_state(did1, "idle")
            assert row1_t2["turn_count"] == 2
            assert row1_t2["prompt_signature"] == sig1
            assert len(sessions) == 1  # same session instance reused!
            listed = await lw_pool.list_workers(tid)
            assert listed["review_enabled"] is False
            assert listed["global_review_enabled"] is False
            assert listed["task_review_override"] is None
            assert listed["workers"][0]["cache_hit_ratio"] > 0

            # 3b) Reuse with evolving role_charter preserves prompt_signature & KV-Cache and injects <assignment_update>
            evolved = await lw_pool.start_workers(
                task_id=tid,
                workers=[{
                    "seat_key": "backend@w1",
                    "role_charter": "Evolved backend charter v2",
                    "spec": "Add webhook verification",
                }],
            )
            assert evolved["workers"][0]["reused"] is True
            row1_evolved = await _wait_for_state(did1, "idle")
            assert row1_evolved["prompt_signature"] == sig1
            assert row1_evolved["role_charter"] == "Evolved backend charter v2"
            assert "<assignment_update>" in sessions[0].prompts[-1]
            assert "Evolved backend charter v2" in sessions[0].prompts[-1]

            # 3c) fresh_session=True starts a clean session (reused=False) and overwrites prompt_file
            fresh = await lw_pool.start_workers(
                task_id=tid,
                workers=[{
                    "seat_key": "backend@w1",
                    "role_charter": "New stricter charter v3",
                    "spec": "Start clean",
                    "fresh_session": True,
                }],
            )
            assert fresh["workers"][0]["reused"] is False
            row1_fresh = await _wait_for_state(did1, "idle")
            assert row1_fresh["prompt_signature"] == sig1
            assert row1_fresh["role_charter"] == "New stricter charter v3"
            sig1_fresh = row1_fresh["prompt_signature"]

            # 4) Spawn second disjoint seat -> triggers LRU eviction of w1 (max_idle_override=1), preserving provider_session_id
            started2 = await lw_pool.start_workers(
                task_id=tid,
                workers=[{"seat_key": "frontend@w2", "role_key": "frontend", "spec": "Build UI", "owned_paths": ["web/src"], "keep_open": True}],
            )
            did2 = started2["workers"][0]["dispatch_id"]
            await _wait_for_state(did2, "idle")
            evicted = await _wait_for_state(did1, "released")
            assert evicted["provider_session_id"] == row1_fresh["provider_session_id"]
            assert evicted["prompt_signature"] == sig1_fresh

            # 5) Send to released seat -> resumes using preserved provider_session_id!
            resumed_send = await lw_pool.send_to_worker(task_id=tid, to="backend@w1", body="Fix edge case")
            assert resumed_send["delivery_mode"] == "resumed"
            assert resumed_send["interrupt_status"] == "resumed"
            assert isinstance(resumed_send["message_id"], int)
            await _wait_for_state(did1, "idle")
            assert sessions[-1].spec.resume_session_id == row1_fresh["provider_session_id"]

            # 6) Real git worktree_mode='worktree' + mid-turn steer + interrupt on working duplex seat + per_turn_fallback
            gates["live@steer"] = asyncio.Event()
            st_steer = await lw_pool.start_workers(
                task_id=tid,
                workers=[{"seat_key": "live@steer", "worktree_mode": "worktree", "spec": "Long task"}],
            )
            steer_did = st_steer["workers"][0]["dispatch_id"]
            steer_wt_path = Path(st_steer["workers"][0]["work_dir"])
            assert steer_wt_path.is_dir() and steer_wt_path.resolve() != repo_dir.resolve()
            assert (steer_wt_path / "README.md").is_file()
            from tests.time_scale_support import time_scale

            steer_sess = sessions[-1]
            await asyncio.wait_for(steer_sess.turn_started.wait(), timeout=2.0 * time_scale())

            steered = await lw_pool.send_to_worker(task_id=tid, to=steer_did, body="Use strict typing", delivery="steer")
            assert steered["delivery_mode"] == "steered" and steered["interrupt_status"] == "steered"
            assert isinstance(steered["message_id"], int)
            assert steer_sess.steers == ["Use strict typing"]

            interrupted = await lw_pool.send_to_worker(task_id=tid, to=steer_did, body="Switch plan", delivery="interrupt")
            assert interrupted["delivery_mode"] == "interrupted" and interrupted["interrupt_status"] == "interrupted"
            await _wait_for_state(steer_did, "idle")
            assert len(steer_sess.prompts) == 2

            # Fallback per_turn_fallback queues cleanly
            gates["fallback@s"] = asyncio.Event()
            st_fb = await lw_pool.start_workers(
                task_id=tid,
                workers=[{"seat_key": "fallback@s", "worktree_mode": "worktree", "spec": "Slow fallback"}],
            )
            fb_did = st_fb["workers"][0]["dispatch_id"]
            fb_wt_path = Path(st_fb["workers"][0]["work_dir"])
            assert fb_wt_path.is_dir()
            fb_sess = sessions[-1]
            await asyncio.wait_for(fb_sess.turn_started.wait(), timeout=2.0 * time_scale())
            queued = await lw_pool.send_to_worker(task_id=tid, to=fb_did, body="After current turn", delivery="steer")
            assert queued["interrupt_status"] == "queued_after_turn"
            gates["fallback@s"].set()
            await _wait_for_state(fb_did, "idle")
            assert len(fb_sess.prompts) == 2

            # 7) Read worker events + real db_room.messages serialization + worker.spec + canonical event kinds
            await db_room.add(
                tid,
                sender_seat="backend@w1",
                sender_kind=MemberKind.WORK.value,
                kind="info",
                body="API routes ready for frontend",
                audience_all=True,
            )
            read_out = await lw_pool.read_worker(did1, limit=20)
            assert read_out["worker"]["dispatch_id"] == did1
            assert isinstance(read_out["worker"]["spec"], str) and read_out["worker"]["spec"]
            assert len(read_out["events"]) >= 2
            canonical_kinds = {"turn_start", "assistant", "tool", "steer", "interrupt", "room", "done", "error"}
            assert all(ev["kind"] in canonical_kinds for ev in read_out["events"])
            assert len(read_out["room_messages"]) == 1
            rm0 = read_out["room_messages"][0]
            assert isinstance(rm0["id"], int)
            assert rm0["sender_seat"] == "backend@w1"
            assert rm0["kind"] == "info"
            assert rm0["body"] == "API routes ready for frontend"

            # 8) Default review_enabled=False -> finish_task completes in 0ms and cleans up git worktrees!
            finished = await lw_pool.finish_task(task_id=tid, status="completed", summary="Auth shipped")
            assert finished["status"] == "completed"
            assert finished["finish_blocked_by_review"] is False
            task_after = await db_tasks.get_task(tid)
            assert task_after is not None and task_after["status"] == "completed"
            assert not steer_wt_path.exists()
            assert not fb_wt_path.exists()
        finally:
            await lw_pool.stop_all()

    run_db(check, monkeypatch, timeout=60)


# --- 4. Optional Async Live Reviewer: On/Off toggle, fast-fix circuit breaker, Finish-Only Convergence ---


def test_async_live_reviewer_toggle_fast_fix_and_finish_convergence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def check(pool):
        proj = await db_projects.create_project(name="rev-proj", work_dir=str(tmp_path))
        proj_id = proj["id"]
        published: list[MessageEnvelope] = []

        class _FakeBus:
            async def publish(self, env: MessageEnvelope) -> None:
                published.append(env)

        sessions: dict[str, _FakeLiveSession] = {}

        def _factory(spec: WorkerSessionSpec) -> _FakeLiveSession:
            s = _FakeLiveSession(spec)
            sessions[spec.seat_key] = s
            return s

        lw_pool = LiveWorkerPool(
            runtime_root=tmp_path,
            bus=_FakeBus(),
            session_factory=_factory,
            convergence_timeout_sec=1.0,
        )
        try:
            started = await lw_pool.start_workers(
                title="Payment refactor",
                project=proj_id,
                workers=[{"seat_key": "dev@w1", "role_key": "dev", "spec": "Refactor billing"}],
            )
            tid = started["task_id"]
            await _wait_for_state(started["workers"][0]["dispatch_id"], "idle")
            assert len((await lw_pool.list_workers(tid))["workers"]) == 1

            # Toggle review ON mid-task -> provisions async shadow reviewer@review
            toggled_on = await lw_pool.set_review(enabled=True, task_id=tid)
            assert toggled_on["review_enabled"] is True
            assert toggled_on["global_review_enabled"] is False
            assert toggled_on["task_review_override"] is True
            rev_did = toggled_on["reviewer_dispatch_id"]
            assert rev_did is not None
            await _wait_for_state(rev_did, "idle")

            # Attempting finish_task while review_verdict == 'pending' -> blocked by Finish-Only Convergence!
            blocked = await lw_pool.finish_task(task_id=tid, status="completed", summary="Done?")
            assert blocked["status"] == "review_pending"
            assert blocked["finish_blocked_by_review"] is True
            assert (await db_tasks.get_task(tid))["status"] != "completed"

            # Clear any initial completion wake emitted before async review was toggled ON;
            # during active review fast-fix rounds 1 & 2, neither work completion nor reviewer
            # changes_requested should wake the coordinator.
            await asyncio.sleep(0)
            published.clear()

            # Fast-fix round 1 & 2: reviewer changes_requested -> 0ms direct steer/dispatch to dev@w1 (NO coordinator wake!)
            r1 = await lw_pool.record_worker_done(
                task_id=tid,
                seat_key="reviewer@review",
                outcome="succeeded",
                summary="Fix null check on line 42",
                verdict="changes_requested",
                target_seat="dev@w1",
            )
            assert r1["fast_fix_dispatched"] is True and r1["fast_fix_round"] == 1
            assert len(published) == 0
            await _wait_for_state(started["workers"][0]["dispatch_id"], "idle")

            r2 = await lw_pool.record_worker_done(
                task_id=tid,
                seat_key="reviewer@review",
                outcome="succeeded",
                summary="Add unit test for timeout",
                verdict="changes_requested",
                target_seat="dev@w1",
            )
            assert r2["fast_fix_dispatched"] is True and r2["fast_fix_round"] == 2
            assert len(published) == 0
            await _wait_for_state(started["workers"][0]["dispatch_id"], "idle")

            # Round 3 hits circuit breaker (>= 2) -> wakes Coordinator task:web:<tid> directly!
            r3 = await lw_pool.record_worker_done(
                task_id=tid,
                seat_key="reviewer@review",
                outcome="succeeded",
                summary="Still failing edge case",
                verdict="changes_requested",
                target_seat="dev@w1",
            )
            assert r3["escalated_to_coordinator"] is True and r3["coordinator_woken"] is True
            assert len(published) == 1
            assert published[0].metadata["target_session_key"] == f"task:web:{tid}"

            # Reviewer approves -> finish_task now converges and completes cleanly!
            await lw_pool.record_worker_done(
                task_id=tid,
                seat_key="reviewer@review",
                outcome="succeeded",
                summary="LGTM",
                verdict="approved",
            )
            finished = await lw_pool.finish_task(task_id=tid, status="completed", summary="Shipped after review")
            assert finished["status"] == "completed" and finished["finish_blocked_by_review"] is False

            # Toggle Off mid-task releases active reviewer & allows 0ms finish!
            started2 = await lw_pool.start_workers(
                title="Hotfix toggle off",
                project=proj_id,
                review_enabled=True,
                workers=[{"seat_key": "dev@w2", "spec": "Quick patch"}],
            )
            tid2 = started2["task_id"]
            assert any(w["role_kind"] == "review" for w in started2["workers"])
            toggled_off = await lw_pool.set_review(enabled=False, task_id=tid2)
            assert toggled_off["review_enabled"] is False
            revs2 = await db_live_workers.list_dispatches(task_id=tid2, role_kind="review")
            assert all(r["state"] == "released" for r in revs2)
            fin2 = await lw_pool.finish_task(task_id=tid2, status="completed", summary="Fast finish after toggle off")
            assert fin2["status"] == "completed" and fin2["finish_blocked_by_review"] is False

            # Global toggle On -> subsequent new tasks inherit review_enabled=True
            glob_on = await lw_pool.set_review(enabled=True, apply_globally=True)
            assert glob_on["global_review_enabled"] is True
            started3 = await lw_pool.start_workers(
                title="Global review task",
                project=proj_id,
                workers=[{"seat_key": "dev@w3", "spec": "Feature with global review"}],
            )
            assert any(w["role_kind"] == "review" for w in started3["workers"])
        finally:
            await lw_pool.stop_all()

    run_db(check, monkeypatch, timeout=60)


# --- 5. 3-way looper_delegate deterministic routing ---


def test_looper_delegate_three_way_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def check(pool):
        await db_projects.create_project(name="delegate-proj", work_dir=str(tmp_path))
        async with pool.acquire() as conn:
            await db_managers.insert_manager(
                {
                    "id": "manager-backend",
                    "name": "Backend Lead",
                    "description": "Owns backend",
                    "system_prompt": "You are backend lead.",
                    "tools": "all",
                    "task_scope": "all",
                    "task_policy": "free",
                    "enabled": True,
                },
                conn=conn,
            )
        published: list[MessageEnvelope] = []

        class _FakeBus:
            async def publish(self, env: MessageEnvelope) -> None:
                published.append(env)

        monkeypatch.setattr("looper.agents.ops.service.operator_call", AsyncMock(return_value=True))
        monkeypatch.setattr("looper.agents.ops.delegate.list_archived_manager_ids", AsyncMock(return_value=frozenset()))
        fleet = SimpleNamespace(get=lambda mid: object() if mid == "manager-backend" else None)

        def _make_call(arguments: dict) -> tuple[Call, Turn]:
            origin = replace(
                MessageEnvelope.create(
                    source=channel_address("web", "channel-web"),
                    target=manager_address("manager"),
                    message_type=MessageType.USER_MESSAGE,
                    payload={"text": "delegate", "channel_context": {"session_id": "web-s1"}},
                    metadata={"origin_channel_id": "channel-web"},
                ),
                message_id="msg-del",
            )
            turn = Turn(channel="web", chat="web-s1", message_id="msg-del", envelope=origin)
            return (
                Call(
                    arguments=arguments,
                    turn=turn,
                    platform=Platform(bus=_FakeBus(), task_router=None, managers=fleet, runtime_root=tmp_path),
                    scope=SimpleNamespace(manager_id="manager"),
                ),
                turn,
            )

        # Path 2: new_task -> pre-creates employee task & routes directly to task:web:<new_tid>
        c_new, t_new = _make_call({
            "to_manager_id": "manager-backend",
            "session_mode": "new_task",
            "subject": "Build v2 API",
            "brief": "Implement v2 endpoints",
        })
        res_new = await ops_delegate._run(c_new)
        new_tid = res_new["task_id"]
        assert new_tid and res_new["routed_session_key"] == f"task:web:{new_tid}"
        assert published[-1].metadata["target_session_key"] == f"task:web:{new_tid}"
        assert f"任务 #{new_tid}" in t_new.blocks[-1]

        # Path 1: existing_task -> derives to_manager_id from task owner and routes directly to task:web:<tid>
        c_exist, t_exist = _make_call({
            "task_id": new_tid,
            "subject": "Follow-up on v2 API",
            "brief": "Also add pagination",
        })
        res_exist = await ops_delegate._run(c_exist)
        assert res_exist["to_manager_id"] == "manager-backend"
        assert res_exist["task_id"] == new_tid
        assert res_exist["routed_session_key"] == f"task:web:{new_tid}"
        assert published[-1].metadata["target_session_key"] == f"task:web:{new_tid}"

        # Path 3: home -> routes to main without creating a task
        c_home, t_home = _make_call({
            "to_manager_id": "manager-backend",
            "session_mode": "home",
            "subject": "Quick sync",
            "brief": "Status question",
        })
        res_home = await ops_delegate._run(c_home)
        assert res_home["task_id"] is None and res_home["routed_session_key"] == "main"
        assert "target_session_key" not in published[-1].metadata
        assert "任务 #" not in t_home.blocks[-1]

    run_db(check, monkeypatch, timeout=60)


# --- 6. Multi-turn CodexAppServerSession JSON-RPC + duplex steer + interrupt ---


def test_codex_app_server_session_multi_turn_steer_and_interrupt(tmp_path: Path):
    fake_server = tmp_path / "fake_codex_app_server.py"
    fake_server.write_text(
        textwrap.dedent(
            """\
            import json, sys, time

            thread_id = "thr-codex-001"
            turn_counter = 0
            steered = []

            def send(obj):
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\\n")
                sys.stdout.flush()

            while True:
                line = sys.stdin.readline()
                if not line:
                    break
                msg = json.loads(line)
                method = msg.get("method")
                req_id = msg.get("id")
                params = msg.get("params") or {}
                if method == "initialize":
                    send({"id": req_id, "result": {"serverInfo": {"name": "fake-codex"}}})
                elif method == "initialized":
                    continue
                elif method == "thread/start":
                    send({"id": req_id, "result": {"thread": {"id": thread_id}}})
                elif method == "thread/resume":
                    thread_id = params.get("threadId") or thread_id
                    send({"id": req_id, "result": {"thread": {"id": thread_id}}})
                elif method == "turn/start":
                    turn_counter += 1
                    tid = f"turn-{turn_counter}"
                    text = params["input"][0]["text"]
                    send({"id": req_id, "result": {"turn": {"id": tid}}})
                    send({"method": "turn/started", "params": {"turn": {"id": tid}}})
                    if "WAIT_STEER" in text:
                        # Wait for turn/steer or turn/interrupt from stdin
                        next_line = sys.stdin.readline()
                        nxt = json.loads(next_line)
                        if nxt.get("method") == "turn/steer":
                            steer_txt = nxt["params"]["input"][0]["text"]
                            steered.append(steer_txt)
                            send({"id": nxt["id"], "result": {"accepted": True}})
                            send({"method": "item/completed", "params": {"item": {"id": "m1", "type": "agentMessage", "text": f"steered:{steer_txt}"}}})
                            send({"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"total": {"inputTokens": 500, "cachedInputTokens": 400, "outputTokens": 50}}}})
                            send({"method": "turn/completed", "params": {"turn": {"id": tid, "status": "completed"}}})
                        elif nxt.get("method") == "turn/interrupt":
                            send({"id": nxt["id"], "result": {"interrupted": True}})
                            send({"method": "turn/completed", "params": {"turn": {"id": tid, "status": "interrupted"}}})
                    else:
                        send({"method": "item/completed", "params": {"item": {"id": f"m-{turn_counter}", "type": "agentMessage", "text": f"reply:{text}"}}})
                        send({"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"total": {"inputTokens": 600, "cachedInputTokens": 500, "outputTokens": 40}}}})
                        send({"method": "turn/completed", "params": {"turn": {"id": tid, "status": "completed"}}})
            """
        ),
        encoding="utf-8",
    )

    async def check():
        sess = CodexAppServerSession(
            [sys.executable, "-u", str(fake_server)],
            cwd=str(tmp_path),
            model="gpt-5-codex",
        )
        try:
            # Turn 1 with immediate mid-turn steer
            events_t1: list[dict] = []
            async def _run_t1():
                async for ev in sess.run_turn("WAIT_STEER initial"):
                    events_t1.append(ev)

            t1 = asyncio.create_task(_run_t1())
            while sess.active_turn_id is None:
                await asyncio.sleep(0.01)
            steer_res = await sess.steer("use pydantic")
            assert steer_res is DeliveryResult.ACCEPTED
            await t1
            assert sess.session_id == "thr-codex-001"
            assert any("steered:use pydantic" in json.dumps(e) for e in events_t1)

            # Turn 2 reuses the SAME warm process & threadId!
            events_t2 = [ev async for ev in sess.run_turn("second turn")]
            assert any("reply:second turn" in json.dumps(e) for e in events_t2)

            # Turn 3 tests graceful turn/interrupt without killing process
            events_t3: list[dict] = []
            async def _run_t3():
                async for ev in sess.run_turn("WAIT_STEER interrupt me"):
                    events_t3.append(ev)

            t3 = asyncio.create_task(_run_t3())
            while sess.active_turn_id is None:
                await asyncio.sleep(0.01)
            assert await sess.interrupt() is True
            await t3
            assert any(e.get("type") == "result" and e.get("is_error") for e in events_t3)
        finally:
            await sess.stop()

    asyncio.run(check())


# --- 7. Native agy acp mid-turn steering (overlapping session/prompt without session/cancel) ---


def test_agy_acp_native_overlapping_prompt_steer_without_cancel(tmp_path: Path):
    prompt_file = tmp_path / ".local" / "prompts" / "agy.md"
    prompt_file.parent.mkdir(parents=True, exist_ok=True)
    prompt_file.write_text("System prompt", encoding="utf-8")

    # Verify AgyRuntime parse_resident_command enables prompt_steers=True
    parsed = parse_agy_resident(["agy", "acp", "--prompt-file", str(prompt_file)], label="test-agy")
    assert parsed.prompt_steers is True

    fake_acp = tmp_path / "fake_agy_acp.py"
    fake_acp.write_text(
        textwrap.dedent(
            """\
            import json, sys

            saw_cancel = False
            pending_prompts = []

            def send(obj):
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\\n")
                sys.stdout.flush()

            while True:
                line = sys.stdin.readline()
                if not line:
                    break
                msg = json.loads(line)
                method = msg.get("method")
                req_id = msg.get("id")
                params = msg.get("params") or {}
                if method == "initialize":
                    send({"id": req_id, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}})
                elif method == "session/new":
                    send({"id": req_id, "result": {"sessionId": "agy-sess-1"}})
                elif method == "session/cancel":
                    saw_cancel = True
                elif method == "session/prompt":
                    pending_prompts.append((req_id, params["prompt"][-1]["text"]))
                    if len(pending_prompts) == 1:
                        # Emit partial update from prompt 1 and wait for overlapping steer prompt!
                        send({
                            "method": "session/update",
                            "params": {
                                "sessionId": "agy-sess-1",
                                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "part1 "}},
                            },
                        })
                    else:
                        first_id, _ = pending_prompts[0]
                        second_id, steer_text = pending_prompts[1]
                        # Settle first prompt, emit steered chunk, settle second prompt — zero cancel!
                        send({"id": first_id, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 100, "outputTokens": 10}}})
                        send({
                            "method": "session/update",
                            "params": {
                                "sessionId": "agy-sess-1",
                                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"steered:{steer_text}:cancel={saw_cancel}"}},
                            },
                        })
                        send({"id": second_id, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 200, "outputTokens": 20}}})
                        pending_prompts.clear()
            """
        ),
        encoding="utf-8",
    )

    async def check():
        spec = AcpResidentSpec(
            argv=[sys.executable, "-u", str(fake_acp)],
            runtime_name="agy",
            executable=sys.executable,
            cwd=str(tmp_path),
            prompt_steers=True,
        )
        acp = AcpResidentSession(
            label="agy-steer-test",
            runtime_label="Agy",
            parse_resident=lambda *a, **kw: spec,
            use_warm_pool=False,
        )
        await acp.start([sys.executable, "-u", str(fake_acp)], cwd=str(tmp_path), signature="sig-1")
        assert acp.can_steer is True

        seen_events: list[dict] = []
        part1_seen = asyncio.Event()

        async def _on_event(ev: dict) -> None:
            seen_events.append(ev)
            if "part1 " in json.dumps(ev):
                part1_seen.set()

        try:
            turn_task = asyncio.create_task(acp.run_turn("start work", _on_event))
            await asyncio.wait_for(part1_seen.wait(), timeout=5.0)
            steer_res = await acp.steer("pivot now")
            assert steer_res is DeliveryResult.ACCEPTED
            turn = await asyncio.wait_for(turn_task, timeout=5.0)
            assert turn.stopped is None
            assert turn.result_event is not None and not turn.result_event.get("is_error")
            assert "steered:pivot now:cancel=False" in str(turn.result_event.get("result") or "")
            # Usage from both prompts folded (100 + 200 = 300 input tokens)!
            assert turn.usage.input_tokens >= 300
        finally:
            await acp.stop()

    asyncio.run(check())


# --- 8. /api/v1/live_workers/* wire contract + non-default Digital Employee manager_sessions + mobile_auth ---


def test_live_workers_api_and_non_default_employee_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Verify read_only mobile devices are denied all 4 write ops
    for op_id in ("live_workers.start", "live_workers.send", "live_workers.stop", "live_workers.set_review"):
        op = api_v1.find("POST", "/api/v1/" + op_id.replace(".", "/"))
        assert op is not None and op.operator_only
        assert mobile_auth.is_read_only_allowed(op) is False
    for op_id in ("live_workers.list", "live_workers.read"):
        op = api_v1.find("POST", "/api/v1/" + op_id.replace(".", "/"))
        assert op is not None and op.operator_only and op.risk == "read"

    async def check(pool):
        proj = await db_projects.create_project(name="api-proj", work_dir=str(tmp_path))
        proj_id = proj["id"]
        async with pool.acquire() as conn:
            await db_managers.insert_manager(
                {
                    "id": "manager-backend",
                    "name": "Backend Lead",
                    "description": "Backend employee",
                    "system_prompt": "Backend prompt",
                    "tools": "all",
                    "task_scope": "all",
                    "task_policy": "free",
                    "enabled": True,
                },
                conn=conn,
            )
        default_mgr = _manager(tmp_path, monkeypatch)
        backend_mgr = _manager(tmp_path, monkeypatch)
        backend_mgr._definition = replace(backend_mgr._definition, id="manager-backend")

        lw_pool = LiveWorkerPool(
            runtime_root=tmp_path,
            session_factory=lambda spec: _FakeLiveSession(spec),
        )
        try:
            async with _serving(tmp_path) as server:
                from looper.agents.ops.clients import ClientOps

                server._client_ops = ClientOps(Platform(bus=None, task_router=None, live_workers=lw_pool))
                server._manager = default_mgr
                server._live_workers = lw_pool
                server._managers = SimpleNamespace(
                    get=lambda mid: default_mgr if mid == "manager" else (backend_mgr if mid == "manager-backend" else None)
                )

                async def call(op_id: str, body: dict | None = None) -> tuple[int, dict]:
                    path = "/api/v1/" + op_id.replace(".", "/")
                    st_code, _, ans_body = await _send(
                        server,
                        f"POST {path}",
                        _bearer(TOKEN),
                        json.dumps(body or {}),
                    )
                    return st_code, ans_body

                # POST /api/v1/live_workers/start
                st, ans = await call(
                    "live_workers.start",
                    {
                        "manager_id": "manager-backend",
                        "title": "API task",
                        "project": proj_id,
                        "workers": [{"seat_key": "api@w1", "spec": "Build API"}],
                    },
                )
                assert st == 200, ans
                tid = ans["result"]["task_id"]
                did = ans["result"]["workers"][0]["dispatch_id"]
                await _wait_for_state(did, "idle")

                # POST /api/v1/live_workers/list
                st, listed = await call("live_workers.list", {"task_id": tid})
                assert st == 200, listed
                assert listed["result"]["coordinator_mode"] == "employee"
                assert listed["result"]["review_enabled"] is False
                assert listed["result"]["global_review_enabled"] is False
                assert listed["result"]["task_review_override"] is None
                assert len(listed["result"]["workers"]) == 1

                # POST /api/v1/live_workers/set_review
                st, rev_on = await call("live_workers.set_review", {"enabled": True, "task_id": tid})
                assert st == 200, rev_on
                assert rev_on["result"]["review_enabled"] is True
                assert rev_on["result"]["reviewer_dispatch_id"] is not None

                # POST /api/v1/live_workers/read
                st, read_ans = await call("live_workers.read", {"dispatch_id": did, "limit": 10})
                assert st == 200, read_ans
                assert read_ans["result"]["worker"]["dispatch_id"] == did
                assert isinstance(read_ans["result"]["events"], list)

                # POST /api/v1/live_workers/send
                st, send_ans = await call("live_workers.send", {"task_id": tid, "to": "api@w1", "body": "Add tests"})
                assert st == 200, send_ans
                assert did in send_ans["result"]["matched_dispatches"]
                await _wait_for_state(did, "idle")

                # POST /api/v1/live_workers/stop
                st, stop_ans = await call("live_workers.stop", {"task_id": tid, "dispatch_id": did, "action": "release"})
                assert st == 200, stop_ans
                assert stop_ans["result"]["stopped"][0]["state"] == "released"

                # Non-default Digital Employee named operator sessions + task session row!
                st, created_op = await call("manager_sessions.create", {"name": "Backend Scratch", "manager_id": "manager-backend"})
                assert st == 200, created_op
                op_id = created_op["result"]["session_id"]

                st, ms_list = await call("manager_sessions.list", {"manager_id": "manager-backend"})
                assert st == 200, ms_list
                by_key = {row["key"]: row for row in ms_list["result"]["sessions"]}
                assert f"operator:web:{op_id}" in by_key
                task_row = by_key.get(f"task:web:{tid}")
                assert task_row is not None and task_row["kind"] == "task"
                assert task_row["task_id"] == tid
                assert task_row["coordinator_mode"] == "employee"
                assert task_row["total_worker_count"] >= 1

                st, renamed_op = await call(
                    "manager_sessions.rename",
                    {"session_id": op_id, "name": "Backend Renamed", "manager_id": "manager-backend"},
                )
                assert st == 200 and renamed_op["result"]["previous_name"] == "Backend Scratch"
                st, arch_op = await call("manager_sessions.archive", {"session_id": op_id, "manager_id": "manager-backend"})
                assert st == 200 and arch_op["result"]["state"] == "archived"
                st, rest_op = await call("manager_sessions.restore", {"session_id": op_id, "manager_id": "manager-backend"})
                assert st == 200 and rest_op["result"]["state"] == "active"

                # Wire parity: live_workers.start accepts "name" without "seat_key"
                st, by_name = await call(
                    "live_workers.start",
                    {
                        "task_id": tid,
                        "workers": [{"name": "qa-1", "role_key": "qa", "spec": "Verify API", "owned_paths": ["tests/api"]}],
                    },
                )
                assert st == 200, by_name
                qa_w = by_name["result"]["workers"][0]
                assert qa_w["seat_key"] == "qa@qa-1"
                await _wait_for_state(qa_w["dispatch_id"], "idle")

                # Wire parity: live_workers.send with delivery='interrupt' returns integer message_id & canonical interrupt_status
                st, send_int = await call(
                    "live_workers.send",
                    {"task_id": tid, "to": "qa@qa-1", "body": "Re-run smoke", "delivery": "interrupt"},
                )
                assert st == 200, send_int
                assert isinstance(send_int["result"]["message_id"], int)
                assert send_int["result"]["interrupt_status"] == "dispatched_idle"
                await _wait_for_state(qa_w["dispatch_id"], "idle")

                # Wire parity: live_workers.read includes worker.spec & room_messages with sender_seat
                await db_room.add(
                    tid,
                    sender_seat="qa@qa-1",
                    sender_kind=MemberKind.WORK.value,
                    kind="info",
                    body="All green",
                    audience_all=True,
                )
                st, qa_read = await call("live_workers.read", {"dispatch_id": qa_w["dispatch_id"], "limit": 10})
                assert st == 200, qa_read
                assert qa_read["result"]["worker"]["spec"]
                assert qa_read["result"]["room_messages"][0]["sender_seat"] == "qa@qa-1"

                # Lazy review toggle on a task with 0 active work dispatches returns 200 OK & reviewer_dispatch_id=None!
                empty_tid = "task-empty-lazy"
                await db_tasks.create_task(
                    task_id=empty_tid,
                    project_id=proj_id,
                    requirement="Empty task",
                    work_dir=str(tmp_path),
                    title="Empty task",
                    manager_id="manager-backend",
                )
                st, lazy_rev = await call("live_workers.set_review", {"enabled": True, "task_id": empty_tid})
                assert st == 200, lazy_rev
                assert lazy_rev["result"]["review_enabled"] is True
                assert lazy_rev["result"]["task_review_override"] is True
                assert lazy_rev["result"]["reviewer_dispatch_id"] is None

                # Ownership guard: default manager cannot reset manager-backend's task session (404)!
                st, bad_reset = await call(
                    "manager_sessions.reset",
                    {"key": f"task:web:{tid}"},
                )
                assert st == 404, bad_reset
        finally:
            await lw_pool.stop_all()

    run_db(check, monkeypatch, timeout=60)


# --- 9. Regression tests: fail-fast profile resolution, steers guard, review non-resurrection, delegate validation ---


def test_live_worker_hardening_profile_failfast_steers_guard_review_non_resurrection_and_delegate_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # build_live_session falls back to ResidentFallbackLiveSession when launch.steers is False for codex
    codex_adapter = ADAPTERS["codex"]
    fake_launch = SimpleNamespace(
        profile=SimpleNamespace(runtime=SimpleNamespace(type="codex", executable="codex")),
        runtime=codex_adapter,
        steers=False,
        model="gpt-5-codex",
        effort="medium",
    )
    monkeypatch.setattr(codex_adapter, "environment", lambda _l: {})
    monkeypatch.setattr(codex_adapter, "resident_command", lambda *a, **kw: ["codex", "exec"])
    prompt_file = tmp_path / "p.md"
    prompt_file.write_text("prompt", encoding="utf-8")
    built = build_live_session(
        launch=fake_launch,
        work_dir=str(tmp_path),
        prompt_file=prompt_file,
        label="codex-nosteer",
        signature="sig-1",
    )
    assert isinstance(built, ResidentFallbackLiveSession)

    async def check(pool):
        proj = await db_projects.create_project(name="audit-proj", work_dir=str(tmp_path))
        proj_id = proj["id"]

        # Unknown explicit profile_id fails fast with NOT_FOUND (never falls back to default runtime)
        lw_real = LiveWorkerPool(runtime_root=tmp_path)
        with pytest.raises(OpError) as prof_exc:
            await lw_real._resolve_settings(
                role_kind="work",
                project_id=proj_id,
                task_id="task-audit-1",
                profile_id="nonexistent-profile-xyz",
            )
        assert prof_exc.value.code is ErrorCode.NOT_FOUND

        # set_review(False) cancels in-flight async review diff and NEVER resurrects released reviewer
        diff_started = asyncio.Event()
        release_diff = asyncio.Event()

        def _slow_diff(work_dir: str, base_sha: str | None):
            diff_started.set()
            # Block briefly so set_review(False) runs while diff is in flight
            import time

            deadline = time.monotonic() + 2.0
            while not release_diff.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            return ("deadbeef", "+added line")

        monkeypatch.setattr(live_workers_mod, "_git_incremental_diff", _slow_diff)
        lw_pool = LiveWorkerPool(
            runtime_root=tmp_path,
            session_factory=lambda spec: _FakeLiveSession(spec),
        )
        try:
            started = await lw_pool.start_workers(
                title="Non-resurrection check",
                project=proj_id,
                review_enabled=True,
                workers=[{"seat_key": "dev@w1", "spec": "Work"}],
            )
            tid = started["task_id"]
            work = next(w for w in started["workers"] if w["role_kind"] == "work")
            rev = next(w for w in started["workers"] if w["role_kind"] == "review")
            await _wait_for_state(work["dispatch_id"], "idle")
            await _wait_for_state(rev["dispatch_id"], "idle")

            # Launch an in-flight async diff review and toggle review OFF mid-flight
            lw_pool._maybe_schedule_async_review(tid, work["dispatch_id"], turn_count=99)
            await asyncio.wait_for(diff_started.wait(), timeout=2.0)
            release_diff.set()
            await lw_pool.set_review(enabled=False, task_id=tid)
            await asyncio.sleep(0.05)
            rev_after = await db_live_workers.get_dispatch(rev["dispatch_id"])
            assert rev_after is not None and rev_after["state"] == "released"
        finally:
            await lw_pool.stop_all()

        # looper_delegate validates target manager BEFORE unarchiving task or mutating coordinator_mode
        async with pool.acquire() as conn:
            await db_managers.insert_manager(
                {
                    "id": "manager-disabled",
                    "name": "Disabled Lead",
                    "description": "Disabled",
                    "system_prompt": "Disabled",
                    "tools": "all",
                    "task_scope": "all",
                    "task_policy": "free",
                    "enabled": False,
                },
                conn=conn,
            )
        archived_tid = "task-archived-del"
        await db_tasks.create_task(
            task_id=archived_tid,
            project_id=proj_id,
            requirement="Archived task",
            work_dir=str(tmp_path),
            title="Archived task",
            manager_id="manager-disabled",
        )
        await db_task_archive.archive_task(archived_tid, status="completed")
        monkeypatch.setattr("looper.agents.ops.service.operator_call", AsyncMock(return_value=True))
        monkeypatch.setattr("looper.agents.ops.delegate.list_archived_manager_ids", AsyncMock(return_value=frozenset()))
        origin = replace(
            MessageEnvelope.create(
                source=channel_address("web", "channel-web"),
                target=manager_address("manager"),
                message_type=MessageType.USER_MESSAGE,
                payload={"text": "delegate", "channel_context": {"session_id": "web-s1"}},
                metadata={"origin_channel_id": "channel-web"},
            ),
            message_id="msg-del-disabled",
        )
        turn = Turn(channel="web", chat="web-s1", message_id="msg-del-disabled", envelope=origin)
        call_obj = Call(
            arguments={"task_id": archived_tid, "subject": "Ping", "brief": "Should reject"},
            turn=turn,
            platform=Platform(bus=None, task_router=None, managers=SimpleNamespace(get=lambda _: None), runtime_root=tmp_path),
            scope=SimpleNamespace(manager_id="manager"),
        )
        with pytest.raises(OpError) as del_exc:
            await ops_delegate._run(call_obj)
        assert del_exc.value.code is ErrorCode.CONFLICT
        # Task must STILL be archived and untouched (planner mode)!
        assert archived_tid in await db_task_archive.archived_ids()
        coord_after = await db_live_workers.get_task_coordinator(archived_tid)
        assert coord_after is not None and coord_after["coordinator_mode"] == "planner"

    run_db(check, monkeypatch, timeout=60)


def test_reviewed_sha_rejects_git_option_injection_and_midturn_review_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # _git_incremental_diff ignores option-like since_sha and passes --end-of-options for valid hex SHAs
    captured_args: list[tuple[str, ...]] = []

    def _fake_git_run(directory, *args, **kwargs):
        captured_args.append(tuple(args))
        if args[:2] == ("rev-parse", "HEAD"):
            return SimpleNamespace(returncode=0, stdout="deadbeef12345678\n")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(live_workers_mod.git_safe, "run", _fake_git_run)
    live_workers_mod._git_incremental_diff(str(tmp_path), "--output=evil.txt")
    assert ("diff",) in captured_args
    assert not any("--output=evil.txt" in arg for call in captured_args for arg in call)

    captured_args.clear()
    live_workers_mod._git_incremental_diff(str(tmp_path), "0123abcd")
    assert ("diff", "--end-of-options", "0123abcd..HEAD") in captured_args

    async def check(pool):
        proj = await db_projects.create_project(name="dedup-proj", work_dir=str(tmp_path))
        proj_id = proj["id"]
        gate = asyncio.Event()
        turn_entered = asyncio.Event()
        scheduled_calls: list[tuple[str, int | None]] = []

        class _GatedSession(_FakeLiveSession):
            async def run_turn(self, prompt, on_event=None):
                turn_entered.set()
                await gate.wait()
                return await super().run_turn(prompt, on_event=on_event)

        lw_pool = LiveWorkerPool(
            runtime_root=tmp_path,
            session_factory=lambda spec: _GatedSession(spec) if spec.role_kind == "work" else _FakeLiveSession(spec),
        )
        orig_schedule = lw_pool._maybe_schedule_async_review

        def _spy_schedule(task_id: str, work_dispatch_id: str, *, turn_count: int | None = None) -> None:
            before = len(lw_pool._scheduled_reviews)
            orig_schedule(task_id, work_dispatch_id, turn_count=turn_count)
            if len(lw_pool._scheduled_reviews) > before:
                scheduled_calls.append((work_dispatch_id, turn_count))

        monkeypatch.setattr(lw_pool, "_maybe_schedule_async_review", _spy_schedule)
        try:
            started = await lw_pool.start_workers(
                title="Mid-turn dedup & SHA check",
                project=proj_id,
                review_enabled=True,
                workers=[{"seat_key": "dev@w1", "spec": "Build"}],
            )
            tid = started["task_id"]
            work = next(w for w in started["workers"] if w["role_kind"] == "work")
            did = work["dispatch_id"]
            await asyncio.wait_for(turn_entered.wait(), timeout=2.0)

            # Option-like reviewed_sha must be rejected by record_worker_done
            with pytest.raises(OpError) as sha_exc:
                await lw_pool.record_worker_done(
                    task_id=tid,
                    seat_key="reviewer@review",
                    outcome="succeeded",
                    verdict="approved",
                    reviewed_sha="--output=evil.txt",
                )
            assert sha_exc.value.code is ErrorCode.INVALID

            # Calling record_worker_done mid-turn (turn 1) records dedup key (did, 1)
            await lw_pool.record_worker_done(
                task_id=tid,
                seat_key="dev@w1",
                outcome="succeeded",
                summary="Turn 1 done mid-turn",
            )
            gate.set()
            await _wait_for_state(did, "idle")
            # Turn 1 completion MUST NOT dispatch a duplicate second review for turn 1
            assert scheduled_calls == [(did, 1)]

            # Starting turn 2 MUST schedule a fresh review keyed at turn 2
            turn_entered.clear()
            gate.clear()
            await lw_pool.send_to_worker(task_id=tid, to=did, body="Follow-up turn 2")
            await asyncio.wait_for(turn_entered.wait(), timeout=2.0)
            await lw_pool.record_worker_done(
                task_id=tid,
                seat_key="dev@w1",
                outcome="succeeded",
                summary="Turn 2 done mid-turn",
            )
            gate.set()
            await _wait_for_state(did, "idle")
            assert scheduled_calls == [(did, 1), (did, 2)]
        finally:
            gate.set()
            await lw_pool.stop_all()

    run_db(check, monkeypatch, timeout=60)
