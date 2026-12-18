"""Wave 2 acceptance tests: Digital Employee per-task coordinator, duplex LiveWorkerPool,
CodexAppServerSession, native agy acp mid-turn steering, 3-way looper_delegate,
optional async live reviewer with On/Off toggle, and /api/v1/live_workers/* API."""

from __future__ import annotations

import asyncio
import json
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
from looper.agents.runtimes.acp_resident import AcpResidentSession, AcpResidentSpec
from looper.agents.runtimes.agy import parse_resident_command as parse_agy_resident
from looper.agents.runtimes.channel import DeliveryResult
from looper.agents.runtimes.codex_steer import CodexAppServerSession
from looper.agents.runtimes.live_session import LiveTurnResult
from looper.agents.session_routing import SessionKind, parse_key_text, task_key
from looper.db import connection, live_workers as db_live_workers, managers as db_managers, projects as db_projects, tasks as db_tasks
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
    wanted = {expected} if isinstance(expected, str) else set(expected)
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        row = await db_live_workers.get_dispatch(dispatch_id)
        if row is not None and row["state"] in wanted:
            return row
        await asyncio.sleep(0.02)
    raise AssertionError(f"dispatch {dispatch_id} did not reach {wanted}; last={await db_live_workers.get_dispatch(dispatch_id)}")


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
            # Rollback cleanly removes added objects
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
        # Fail-closed text parsing
        with pytest.raises(ValueError, match="never parsed"):
            parse_key_text("task:web:task-abc")

        mgr = _manager(tmp_path, monkeypatch)
        ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1")
        mgr.ops = ops

        # Unbound task key fails closed to non-main
        assert ops.route_of("task:web:task-abc").kind is SessionKind.DM

        # SessionRouter.target routes target_session_key directly to task:web:<task_id>
        env = MessageEnvelope.create(
            source=channel_address("web", "channel-web"),
            target=manager_address("manager"),
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "Coordinate workers"},
            metadata={"target_session_key": "task:web:task-abc"},
        )
        sess = await mgr._router.target(env)
        assert sess is not None and sess.key == "task:web:task-abc"
        assert sess.route == task_key("task-abc")
        assert ops.route_of("task:web:task-abc") == task_key("task-abc")

        # Static MANAGER_TOOLS unchanged; baseline off mounts none on main; task session mounts all 6!
        assert "looper_worker_start" not in {t.name for t in MANAGER_TOOLS}
        main_scope = await ops._with_live_worker_tools(await ops.current_scope(), session_key="main")
        assert "looper_worker_start" not in main_scope.tools
        task_scope = await ops._with_live_worker_tools(await ops.current_scope(), session_key="task:web:task-abc")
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
        proj = await db_projects.create_project(name="live-proj", work_dir=str(tmp_path))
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

            # 2) Shared owned_paths mutual exclusion: overlapping or empty rejected with CONFLICT
            with pytest.raises(OpError) as overlap_exc:
                await lw_pool.start_workers(
                    task_id=tid,
                    workers=[{"seat_key": "backend@w2", "spec": "Touch auth", "owned_paths": ["looper/auth/token.py"]}],
                )
            assert overlap_exc.value.code is ErrorCode.CONFLICT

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

            # 4) Spawn second disjoint seat -> triggers LRU eviction of w1 (max_idle_override=1), preserving provider_session_id
            started2 = await lw_pool.start_workers(
                task_id=tid,
                workers=[{"seat_key": "frontend@w2", "role_key": "frontend", "spec": "Build UI", "owned_paths": ["web/src"], "keep_open": True}],
            )
            did2 = started2["workers"][0]["dispatch_id"]
            await _wait_for_state(did2, "idle")
            evicted = await db_live_workers.get_dispatch(did1)
            assert evicted is not None and evicted["state"] == "released"
            assert evicted["provider_session_id"] == row1["provider_session_id"]
            assert evicted["prompt_signature"] == sig1

            # 5) Send to released seat -> resumes using preserved provider_session_id!
            resumed_send = await lw_pool.send_to_worker(task_id=tid, to="backend@w1", body="Fix edge case")
            assert resumed_send["delivery_mode"] == "resumed"
            await _wait_for_state(did1, "idle")
            assert sessions[-1].spec.resume_session_id == row1["provider_session_id"]

            # 6) Mid-turn steer + interrupt on working duplex seat, and queued_after_turn on per_turn_fallback
            gates["live@steer"] = asyncio.Event()
            st_steer = await lw_pool.start_workers(
                task_id=tid,
                workers=[{"seat_key": "live@steer", "worktree_mode": "worktree", "spec": "Long task"}],
            )
            steer_did = st_steer["workers"][0]["dispatch_id"]
            steer_sess = sessions[-1]
            await asyncio.wait_for(steer_sess.turn_started.wait(), timeout=2.0)

            steered = await lw_pool.send_to_worker(task_id=tid, to=steer_did, body="Use strict typing", delivery="steer")
            assert steered["delivery_mode"] == "steered" and steered["interrupt_status"] == "steered"
            assert steer_sess.steers == ["Use strict typing"]

            interrupted = await lw_pool.send_to_worker(task_id=tid, to=steer_did, body="Switch plan", interrupt=True)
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
            fb_sess = sessions[-1]
            await asyncio.wait_for(fb_sess.turn_started.wait(), timeout=2.0)
            queued = await lw_pool.send_to_worker(task_id=tid, to=fb_did, body="After current turn", delivery="steer")
            assert queued["interrupt_status"] == "queued_after_turn"
            gates["fallback@s"].set()
            await _wait_for_state(fb_did, "idle")
            assert len(fb_sess.prompts) == 2

            # 7) Read worker events
            read_out = await lw_pool.read_worker(did1, limit=20)
            assert read_out["worker"]["dispatch_id"] == did1
            assert len(read_out["events"]) >= 2

            # 8) Default review_enabled=False -> finish_task completes in 0ms with zero review gate!
            finished = await lw_pool.finish_task(task_id=tid, status="completed", summary="Auth shipped")
            assert finished["status"] == "completed"
            assert finished["finish_blocked_by_review"] is False
            task_after = await db_tasks.get_task(tid)
            assert task_after is not None and task_after["status"] == "completed"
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
        finally:
            await lw_pool.stop_all()

    run_db(check, monkeypatch, timeout=60)
