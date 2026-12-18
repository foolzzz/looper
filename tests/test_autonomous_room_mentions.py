"""Wave 1 tests: Single Task Room @mention async autonomous collaboration, Peer Critic consensus,
inline Wake-on-Mention delivery matrix, dual-dimension 3-round hard circuit breaker, and Decision 2-A."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import live_workers as live_workers_mod, room
from looper.agents.live_workers import (
    LiveWorkerPool,
    WorkerSessionSpec,
    format_room_message_payload,
)
from looper.agents.message import MessageEnvelope
from looper.agents.ops import ErrorCode, OpError
from looper.agents.ops.room import RoomOps
from looper.agents.room import (
    MemberKind,
    MessageKind,
    Reason,
    RoomService,
    Seat,
    Target,
    check_scope,
    extract_mentions,
)
from looper.agents.runtimes.channel import DeliveryResult
from looper.agents.runtimes.live_session import LiveTurnResult
from looper.agents.v1_domains import task_interactions
from looper.db import live_workers as db_live_workers, projects as db_projects, room as db_room, tasks as db_tasks
from tests.db_support import DSN, run_db


class _FakeSession:
    def __init__(
        self,
        spec: WorkerSessionSpec,
        *,
        can_steer: bool = True,
        gate: asyncio.Event | None = None,
    ) -> None:
        self.spec = spec
        self.runtime_type = "claude-code"
        self.transport_mode = "duplex_chat"
        self._can_steer = can_steer
        self._session_id = spec.resume_session_id or f"prov-{spec.seat_key}-{spec.dispatch_id[-4:]}"
        self.prompts: list[str] = []
        self.steers: list[str] = []
        self.interrupts = 0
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
        await on_event({"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}})
        if self.gate is not None:
            await self.gate.wait()
        return LiveTurnResult(
            outcome="succeeded",
            summary=f"handled by {self.spec.seat_key}",
            session_id=self._session_id,
            cached_input_tokens=400,
            total_input_tokens=1000,
            files_modified=[],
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
        return None


async def _wait_state(dispatch_id: str, expected: str, *, timeout: float = 5.0) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        row = await db_live_workers.get_dispatch(dispatch_id)
        if row is not None and row["state"] == expected:
            return row
        await asyncio.sleep(0.02)
    raise AssertionError(f"dispatch {dispatch_id} did not reach state {expected!r}")


# --- Pure unit tests (no DB required) ---


def test_extract_mentions_ignores_code_and_emails_and_maps_aliases():
    body = (
        "Hi @backend, please check user@example.com and `@ignored_inline`.\n"
        "```python\n"
        "@ignored_fenced\n"
        "def foo(): pass\n"
        "```\n"
        "Also looping @web. and @lead: plus @coordinator and @backend again."
    )
    assert extract_mentions(body) == ["backend", "web", "planner"]


def test_decision_3a_bidirectional_reviewer_scope_employee_vs_planner():
    worker = Seat("backend", "backend", MemberKind.WORK, run="live-1")
    reviewer = Seat("reviewer@review", "reviewer", MemberKind.REVIEW, run="live-2")
    to_review = [Target("reviewer@review", frozenset({MemberKind.REVIEW}), ("reviewer@review",))]
    to_work = [Target("backend", frozenset({MemberKind.WORK}), ("backend",))]
    q_from_worker = {"id": 10, "sender_seat": "backend", "kind": "question", "audience": ["reviewer@review"]}
    q_from_reviewer = {"id": 11, "sender_seat": "reviewer@review", "kind": "question", "audience": ["backend"]}

    # Legacy planner mode forbids WORK -> REVIEW question and REVIEW -> WORK answer.
    with pytest.raises(OpError) as exc1:
        check_scope(worker, MessageKind.QUESTION, everyone=False, targets=to_review, reply=None, employee_mode=False)
    assert exc1.value.code is ErrorCode.FORBIDDEN
    with pytest.raises(OpError) as exc2:
        check_scope(reviewer, MessageKind.ANSWER, everyone=False, targets=to_work, reply=q_from_worker, employee_mode=False)
    assert exc2.value.code is ErrorCode.FORBIDDEN

    # Employee mode (Decision 3-A): Peer Critic allows bidirectional question/answer.
    check_scope(worker, MessageKind.QUESTION, everyone=False, targets=to_review, reply=None, employee_mode=True)
    check_scope(worker, MessageKind.ANSWER, everyone=False, targets=to_review, reply=q_from_reviewer, employee_mode=True)
    check_scope(reviewer, MessageKind.QUESTION, everyone=False, targets=to_work, reply=None, employee_mode=True)
    check_scope(reviewer, MessageKind.ANSWER, everyone=False, targets=to_work, reply=q_from_worker, employee_mode=True)
    # Lobbying info/announce to Reviewer stays forbidden even in employee mode.
    with pytest.raises(OpError) as exc3:
        check_scope(worker, MessageKind.INFO, everyone=False, targets=to_review, reply=None, employee_mode=True)
    assert exc3.value.code is ErrorCode.FORBIDDEN


def test_task_interactions_uses_room_ops_room_attribute():
    fake_room = SimpleNamespace(operator_post=AsyncMock(return_value={"id": 1, "message": {"id": 1, "from": "operator", "to": "all", "kind": "announce", "body": "hi"}, "delivery": []}))
    server = SimpleNamespace(
        _room_ops=RoomOps(fake_room, url="http://127.0.0.1:9999"),
        _web_adapter=SimpleNamespace(_address="web"),
    )
    op = next(o for o in task_interactions.OPERATIONS if o.operation_id == "tasks.room_post")
    res = asyncio.run(task_interactions.run(
        server, op, {"task_id": "task-1", "body": "@backend check", "kind": "info"},
        SimpleNamespace(kind="operator", client_id=None), {},
    ))
    assert res["id"] == 1
    fake_room.operator_post.assert_awaited_once()


def test_format_room_message_payload_carries_inline_body_and_refs():
    text = format_room_message_payload({
        "id": 42,
        "thread_id": 40,
        "round_no": 2,
        "sender_seat": "web",
        "kind": "question",
        "body": "@backend Is status_code an int?",
        "refs": [{"file": "api/schema.py"}, {"commit": "abc1234"}],
    })
    assert "[ROOM #42 thread=40 round=2 from=@web kind=question]" in text
    assert "@backend Is status_code an int?" in text
    assert "api/schema.py" in text
    assert "abc1234" in text


# --- PostgreSQL integration tests ---


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_mention_delivery_matrix_roster_cold_wake_and_task_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def check(pool):
        proj = await db_projects.create_project(name="room-auto", work_dir=str(tmp_path))
        await pool.execute("UPDATE projects SET room_post_per_minute = 60 WHERE id = $1", proj["id"])
        published: list[MessageEnvelope] = []

        class _Bus:
            async def publish(self, env: MessageEnvelope) -> None:
                published.append(env)

        sessions: dict[str, list[_FakeSession]] = {}
        gates: dict[str, asyncio.Event] = {}
        can_steer_map: dict[str, bool] = {"backend": True, "web": False}
        clock_now = [1000.0]

        def factory(spec: WorkerSessionSpec) -> _FakeSession:
            s = _FakeSession(
                spec,
                can_steer=can_steer_map.get(spec.seat_key, True),
                gate=gates.get(spec.seat_key),
            )
            sessions.setdefault(spec.seat_key, []).append(s)
            return s

        room_svc = RoomService(bus=_Bus(), batch_seconds=0.01)
        room_ops = RoomOps(room_svc, url="http://127.0.0.1:9999")
        lw_pool = LiveWorkerPool(
            runtime_root=tmp_path,
            bus=_Bus(),
            room=room_svc,
            room_ops=room_ops,
            session_factory=factory,
            clock=lambda: clock_now[0],
        )
        room_svc.live_workers_provider = lw_pool.room_members
        room_svc.live_worker_pool = lw_pool
        room_ops.live_workers = lw_pool

        try:
            # Start backend (working, can_steer=True) and web (working, can_steer=False)
            gates["backend"] = asyncio.Event()
            gates["web"] = asyncio.Event()
            started = await lw_pool.start_workers(
                title="Autonomous room task",
                project=proj["id"],
                workers=[
                    {"seat_key": "backend", "role_key": "backend", "owned_paths": ["api"], "spec": "Build API"},
                    {"seat_key": "web", "role_key": "web", "owned_paths": ["web"], "spec": "Build UI"},
                ],
            )
            tid = started["task_id"]
            b_did = started["workers"][0]["dispatch_id"]
            w_did = started["workers"][1]["dispatch_id"]
            await asyncio.wait_for(sessions["backend"][0].turn_started.wait(), timeout=2.0)
            await asyncio.wait_for(sessions["web"][0].turn_started.wait(), timeout=2.0)

            # Verify <team_roster> is injected in First User Prompt, NOT frozen prompt.md!
            assert "<team_roster" in sessions["backend"][0].prompts[0]
            assert "@web" in sessions["backend"][0].prompts[0]
            prompt_md = sessions["backend"][0].spec.prompt_file.read_text(encoding="utf-8")
            assert "<team_roster" not in prompt_md
            assert "Green Zone" in prompt_md

            # Verify room.task_view merges Live Worker seats!
            view = await room.task_view(tid)
            assert view is not None
            seat_names = {s["seat"] for s in view["seats"]}
            assert {"backend", "web"} <= seat_names

            # 1. Working + can_steer=True -> 0ms inline steer!
            web_seat = Seat("web", "web", MemberKind.WORK, run=f"live-{w_did}")
            backend_seat = Seat("backend", "backend", MemberKind.WORK, run=f"live-{b_did}")
            p1 = await room_svc.post(tid, web_seat, kind="question", body="@backend What field name for user id?")
            assert p1["delivery"][0]["state"] == "steered"
            assert len(sessions["backend"][0].steers) == 1
            assert "[ROOM #" in sessions["backend"][0].steers[0]
            assert "What field name for user id?" in sessions["backend"][0].steers[0]
            m1 = await db_room.get(tid, p1["id"])
            assert m1["delivery_state"] == "steered" and m1["first_action_at"] is not None

            # 2. Working + can_steer=False -> queued (NEVER calls interrupt()!)
            p2 = await room_svc.post(tid, backend_seat, kind="answer", body="@web Use `user_id` string.", resolved=True)
            # reply_to auto-bound to p1["id"]!
            m2 = await db_room.get(tid, p2["id"])
            assert m2["reply_to"] == p1["id"]
            assert m2["resolved_by"] == "peer"
            assert m2["delivery_state"] == "queued"
            assert sessions["web"][0].interrupts == 0

            # Answer with no open question downgrades cleanly to kind='info' (no DB CHECK error!)
            p_info = await room_svc.post(tid, backend_seat, kind="answer", body="@web Extra note")
            m_info = await db_room.get(tid, p_info["id"])
            assert m_info["kind"] == "info" and m_info["reply_to"] is None

            # Finish working turns so both seats become idle
            gates["backend"].set()
            gates["web"].set()
            await _wait_state(b_did, "idle")
            await _wait_state(w_did, "idle")
            # Queued prompt drained cleanly on web's turn loop
            assert any("Use `user_id` string." in pr for pr in sessions["web"][0].prompts)

            # 3. Idle -> woken
            gates.pop("backend", None)
            p3 = await room_svc.post(tid, web_seat, kind="question", body="@backend Does pagination use cursor?")
            assert p3["delivery"][0]["state"] == "woken"
            await _wait_state(b_did, "idle")

            # 4. Released with provider_session_id -> concurrent @mentions serialized (1 cold resume, never double!)
            await lw_pool.stop_workers(task_id=tid, dispatch_id=b_did, action="release")
            assert (await db_live_workers.get_dispatch(b_did))["state"] == "released"
            before_count = len(sessions["backend"])
            # Two concurrent mentions to released backend: first resumes, second steers/queues on resumed handle
            gates["backend"] = asyncio.Event()
            res_a, res_b = await asyncio.gather(
                room_svc.post(tid, web_seat, kind="question", body="@backend Concurrent Q1?"),
                room_svc.post(tid, web_seat, kind="question", body="@backend Concurrent Q2?"),
            )
            assert len(sessions["backend"]) == before_count + 1  # ZERO double-resume!
            states = {res_a["delivery"][0]["state"], res_b["delivery"][0]["state"]}
            assert "resumed" in states
            gates["backend"].set()
            await _wait_state(b_did, "idle")

            # 5. Cold-wake sliding-window cap: 3 resumes in 5 min allowed, 4th is ignored + wakes @lead
            gates.pop("backend", None)
            for idx in range(2):
                await lw_pool.stop_workers(task_id=tid, dispatch_id=b_did, action="release")
                r = await room_svc.post(tid, web_seat, kind="info", body=f"@backend cold wake #{idx + 2}")
                assert r["delivery"][0]["state"] == "resumed"
                await _wait_state(b_did, "idle")
            await lw_pool.stop_workers(task_id=tid, dispatch_id=b_did, action="release")
            r_capped = await room_svc.post(tid, web_seat, kind="info", body="@backend cold wake #4 over cap")
            assert r_capped["delivery"][0]["state"] == "ignored"
            assert (await db_room.get(tid, r_capped["id"]))["delivery_state"] == "ignored"
        finally:
            await lw_pool.stop_all()

    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_dual_dimension_ping_pong_hard_circuit_breaker_and_authority_unlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def check(pool):
        proj = await db_projects.create_project(name="breaker-proj", work_dir=str(tmp_path))
        await pool.execute("UPDATE projects SET room_post_per_minute = 60 WHERE id = $1", proj["id"])
        published: list[MessageEnvelope] = []

        class _Bus:
            async def publish(self, env: MessageEnvelope) -> None:
                published.append(env)

        sessions: dict[str, _FakeSession] = {}

        def factory(spec: WorkerSessionSpec) -> _FakeSession:
            s = _FakeSession(spec)
            sessions[spec.seat_key] = s
            return s

        room_svc = RoomService(bus=_Bus(), batch_seconds=0.01)
        lw_pool = LiveWorkerPool(runtime_root=tmp_path, bus=_Bus(), room=room_svc, session_factory=factory)
        room_svc.live_workers_provider = lw_pool.room_members
        room_svc.live_worker_pool = lw_pool

        try:
            started = await lw_pool.start_workers(
                title="Breaker task",
                project=proj["id"],
                workers=[
                    {"seat_key": "a", "role_key": "a", "owned_paths": ["a"], "spec": "Work A"},
                    {"seat_key": "b", "role_key": "b", "owned_paths": ["b"], "spec": "Work B"},
                    {"seat_key": "c", "role_key": "c", "owned_paths": ["c"], "spec": "Work C"},
                ],
            )
            tid = started["task_id"]
            for w in started["workers"]:
                await _wait_state(w["dispatch_id"], "idle")

            seat_a = Seat("a", "a", MemberKind.WORK, run="r-a")
            seat_b = Seat("b", "b", MemberKind.WORK, run="r-b")
            seat_c = Seat("c", "c", MemberKind.WORK, run="r-c")

            # Dimension 1: 2-peer alternating 6 messages (3 full rounds) ok; 7th trips hard circuit breaker!
            first = await room_svc.post(tid, seat_a, kind="question", body="@b Round 1a")
            thread_id = first["thread_id"]
            for i in range(5):
                sender, target = (seat_b, "@a") if i % 2 == 0 else (seat_a, "@b")
                res = await room_svc.post(tid, sender, kind="question", body=f"{target} ping {i + 2}", reply_to=first["id"])
                assert not res.get("circuit_broken")
            # Wait idle so we can verify 7th message NEVER wakes b!
            for w in started["workers"]:
                await _wait_state(w["dispatch_id"], "idle")
            b_prompts_before = len(sessions["b"].prompts)

            tripped = await room_svc.post(tid, seat_a, kind="question", body="@b Round 4 should trip", reply_to=first["id"])
            assert tripped.get("circuit_broken") is True
            assert tripped["delivery"][0]["state"] == "circuit_broken"
            assert len(sessions["b"].prompts) == b_prompts_before  # HARD-BLOCKED!
            # 8th message stays circuit-broken (NOT just `==`!)
            still_broken = await room_svc.post(tid, seat_b, kind="question", body="@a Still broken", reply_to=first["id"])
            assert still_broken.get("circuit_broken") is True

            # Notice was posted once
            all_msgs = await db_room.thread_messages(tid, thread_id)
            notices = [m for m in all_msgs if m.get("reason") == Reason.PING_PONG_CIRCUIT_BREAK.value]
            assert len(notices) == 1

            # Operator posting on that thread unlocks the breaker & marks resolved_by='operator'!
            op_res = await room_svc.operator_post(tid, body="@a @b Use option X.", kind="info", reply_to=first["id"])
            assert op_res["message"]["resolved_by"] == "operator"
            # Wait idle, then peers can exchange again cleanly
            for w in started["workers"]:
                await _wait_state(w["dispatch_id"], "idle")
            unlocked = await room_svc.post(tid, seat_a, kind="info", body="@b Got operator ruling", reply_to=first["id"])
            assert not unlocked.get("circuit_broken")

            # Dimension 2: 3-peer circular bypass (A -> B -> C -> A ...) trips on 10th message (min(12, 3*3)=9)!
            ring_root = await room_svc.post(tid, seat_a, kind="question", body="@b Ring msg 1")
            last_id = ring_root["id"]
            ring_seq = [(seat_b, "@c"), (seat_c, "@a"), (seat_a, "@b")]
            for step in range(8):
                s, t = ring_seq[step % 3]
                r = await room_svc.post(tid, s, kind="question", body=f"{t} Ring msg {step + 2}", reply_to=last_id)
                assert not r.get("circuit_broken"), f"unexpected trip at msg {step + 2}"
                assert r["thread_id"] == ring_root["thread_id"]
                last_id = r["id"]
            # 10th peer message trips Dimension 2!
            ring_trip = await room_svc.post(tid, seat_a, kind="question", body="@b Ring msg 10 trips!", reply_to=last_id)
            assert ring_trip.get("circuit_broken") is True
        finally:
            await lw_pool.stop_all()

    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_peer_critic_consensus_lifecycle_and_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def check(pool):
        proj = await db_projects.create_project(name="consensus-proj", work_dir=str(tmp_path))

        def factory(spec: WorkerSessionSpec) -> _FakeSession:
            return _FakeSession(spec)

        room_svc = RoomService(batch_seconds=0.01)
        lw_pool = LiveWorkerPool(runtime_root=tmp_path, room=room_svc, session_factory=factory)
        room_svc.live_workers_provider = lw_pool.room_members
        room_svc.live_worker_pool = lw_pool

        try:
            started = await lw_pool.start_workers(
                title="Consensus feature",
                project=proj["id"],
                review_enabled=True,
                workers=[{"seat_key": "backend", "role_key": "backend", "owned_paths": ["api"], "spec": "Implement endpoint"}],
            )
            tid = started["task_id"]
            b_did = started["workers"][0]["dispatch_id"]
            await _wait_state(b_did, "idle")

            # Peer Critic (reviewer@review) challenges backend in the Task Room!
            rev_seat = Seat("reviewer@review", "reviewer", MemberKind.REVIEW, run="live-rev")
            b_seat = Seat("backend", "backend", MemberKind.WORK, run=f"live-{b_did}")
            challenge = await room_svc.post(
                tid, rev_seat, kind="question", body="@backend Missing 404 handling when project_id is absent?"
            )
            await _wait_state(b_did, "idle")

            # Consensus is NOT ready while Peer Critic's concern is open!
            listed = await lw_pool.list_workers(tid)
            assert listed["consensus"]["ready"] is False
            assert len(listed["consensus"]["open_concerns"]) == 1
            assert listed["consensus"]["open_concerns"][0]["from"] == "reviewer@review"

            blocked = await lw_pool.finish_task(task_id=tid, status="completed", summary="Ship?")
            assert blocked["status"] == "consensus_pending"
            assert blocked["finish_blocked_by_consensus"] is True

            # Backend fixes and answers Reviewer with resolved=True -> consensus becomes ready!
            ans = await room_svc.post(
                tid, b_seat, kind="answer", body="@reviewer@review Added 404 check + unit test.", reply_to=challenge["id"], resolved=True
            )
            assert ans["resolved_by"] == "peer"
            await _wait_state(b_did, "idle")
            rev_row = await db_live_workers.get_dispatch_by_seat(tid, "reviewer@review")
            assert rev_row is not None
            await _wait_state(rev_row["id"], "idle")

            # Peer Critic signals no remaining concerns via looper_worker_done
            await lw_pool.record_worker_done(task_id=tid, seat_key="reviewer@review", outcome="succeeded", summary="Verified 404 test, LGTM")

            listed_ready = await lw_pool.list_workers(tid)
            assert listed_ready["consensus"]["ready"] is True
            assert listed_ready["consensus"]["open_concerns"] == []

            finished = await lw_pool.finish_task(task_id=tid, status="completed", summary="Shipped with consensus")
            assert finished["status"] == "completed"
            assert finished["finish_blocked_by_consensus"] is False
            assert finished["finish_blocked_by_review"] is False
        finally:
            await lw_pool.stop_all()

    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_decision_2a_direct_chat_worktree_preserved_on_reap_and_guarded_on_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    async def check(pool):
        lw_pool = LiveWorkerPool(runtime_root=tmp_path, session_factory=lambda spec: _FakeSession(spec))
        wt_dir = tmp_path / ".local" / "live-workers" / "direct" / "dc-1" / "worktree"
        wt_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "worktree", "add", "-q", "-B", "looper/spec-dc-1", str(wt_dir), "HEAD"],
            cwd=repo, check=True,
        )
        # Create dirty uncommitted file in direct-chat worktree
        (wt_dir / "wip.txt").write_text("uncommitted work\n", encoding="utf-8")

        from datetime import datetime, timedelta, timezone
        row = await db_live_workers.upsert_direct_chat_dispatch({
            "id": "lw-dc-1",
            "manager_id": "manager",
            "seat_key": "backend",
            "role_kind": "work",
            "role_key": "backend",
            "worktree_mode": "worktree",
            "work_dir": str(wt_dir),
            "workspace_id": str(repo),
            "state": "idle",
            "idle_expires_at": datetime.now(timezone.utc) - timedelta(minutes=5),
        })
        assert row["task_id"] is None and row["dispatch_kind"] == "direct_chat"

        # 1. Idle reap releases handle/row but PRESERVES worktree!
        reaped = await lw_pool.reap_expired_idle()
        assert "lw-dc-1" in reaped
        assert wt_dir.is_dir() and (wt_dir / "wip.txt").exists()

        # 2. Explicit close refuses dirty worktree with 409 Conflict unless force=True!
        with pytest.raises(OpError) as exc:
            await lw_pool.close_direct_chat_dispatch("lw-dc-1", force=False)
        assert exc.value.code is ErrorCode.CONFLICT
        assert "wip.txt" in str(exc.value)
        assert wt_dir.is_dir()

        # 3. Explicit close with force=True removes the dirty worktree cleanly!
        closed = await lw_pool.close_direct_chat_dispatch("lw-dc-1", force=True)
        assert closed["worktree_removed"] is True
        assert not wt_dir.exists()

    run_db(check, monkeypatch)
