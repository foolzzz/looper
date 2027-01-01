"""Unit tests for room peer-wake suppression and live worker cancellation attribution."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import live_workers as lw_mod
from looper.agents.live_workers import (
    LiveWorkerPool,
    _LiveHandle,
    format_room_message_payload,
)
from looper.agents.room import MemberKind, MessageKind, RoomService, Seat
from looper.agents.runtimes.live_session import DeliveryResult, LiveTurnResult


class _StubSession:
    def __init__(
        self,
        *,
        can_steer: bool = False,
        gate: asyncio.Event | None = None,
        session_id: str = "sess-stub-1",
    ) -> None:
        self.can_steer = can_steer
        self.gate = gate
        self.session_id = session_id
        self.runtime_type = "codex"
        self.steers: list[str] = []
        self.prompts: list[str] = []
        self.stopped = False
        self.turn_started = asyncio.Event()

    async def steer(self, text: str) -> DeliveryResult:
        self.steers.append(text)
        return DeliveryResult.ACCEPTED if self.can_steer else DeliveryResult.UNSUPPORTED

    async def run_turn(
        self,
        prompt: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> LiveTurnResult:
        del on_event
        self.prompts.append(prompt)
        self.turn_started.set()
        if self.gate is not None:
            await self.gate.wait()
        return LiveTurnResult(outcome="succeeded", summary="ok", session_id=self.session_id)

    async def stop(self) -> None:
        self.stopped = True


@pytest.mark.parametrize(
    ("sender_kind", "msg", "everyone", "expected"),
    [
        (MemberKind.OPERATOR, {"kind": MessageKind.ANNOUNCE.value}, True, True),
        (MemberKind.PLANNER, {"kind": MessageKind.INFO.value}, True, True),
        (MemberKind.LOOPER, {"kind": MessageKind.INFO.value}, True, True),
        (MemberKind.WORK, {"kind": MessageKind.QUESTION.value}, True, True),
        (MemberKind.WORK, {"kind": MessageKind.INTERFACE.value}, True, True),
        (MemberKind.WORK, {"kind": MessageKind.ANNOUNCE.value}, True, False),
        (MemberKind.WORK, {"kind": MessageKind.INFO.value}, True, False),
        (MemberKind.REVIEW, {"kind": MessageKind.INFO.value}, True, False),
        (MemberKind.WORK, {"kind": MessageKind.INFO.value, "resolved_by": "peer"}, False, False),
        (MemberKind.WORK, {"kind": MessageKind.ANNOUNCE.value, "resolved_by": "peer"}, False, False),
        (MemberKind.WORK, {"kind": MessageKind.INFO.value, "reply_to": 10, "round_no": 2}, False, False),
        (MemberKind.WORK, {"kind": MessageKind.ANNOUNCE.value, "reply_to": 10, "round_no": 3}, False, False),
        (MemberKind.WORK, {"kind": MessageKind.INFO.value, "reply_to": None, "round_no": 1, "body": "Confirmed, no reply needed."}, False, False),
        (MemberKind.WORK, {"kind": MessageKind.INFO.value, "reply_to": None, "round_no": 1, "body": "确认结案，无需再回复"}, False, False),
        (MemberKind.WORK, {"kind": MessageKind.INFO.value, "reply_to": None, "round_no": 1, "body": "Updated schema field; please check."}, False, True),
        (MemberKind.WORK, {"kind": MessageKind.INFO.value, "reply_to": None, "round_no": 1}, False, True),
        (MemberKind.WORK, {"kind": MessageKind.ESCALATION.value, "reply_to": None, "round_no": 1}, False, True),
        (MemberKind.WORK, {"kind": MessageKind.ANSWER.value, "resolved_by": "peer", "reply_to": 10, "round_no": 2}, False, True),
    ],
)
def test_should_wake_idle_live_seat(
    sender_kind: MemberKind,
    msg: dict[str, Any],
    everyone: bool,
    expected: bool,
) -> None:
    sender = Seat("seat_a", "seat_a", sender_kind)
    assert RoomService._should_wake_idle_live_seat(sender, msg, everyone=everyone) is expected


def test_format_room_message_payload_suppresses_ack_for_info_announce_and_resolved() -> None:
    info_payload = format_room_message_payload(
        {"id": 10, "thread_id": 10, "round_no": 1, "sender_seat": "lane_a", "kind": "info", "body": "Aligned timestamps."}
    )
    assert "do NOT send a polite acknowledgement" in info_payload

    announce_payload = format_room_message_payload(
        {"id": 11, "thread_id": 11, "round_no": 1, "sender_seat": "lane_a", "kind": "announce", "body": "Done."}
    )
    assert "do NOT send a polite acknowledgement" in announce_payload

    resolved_payload = format_room_message_payload(
        {
            "id": 12,
            "thread_id": 10,
            "round_no": 2,
            "sender_seat": "lane_a",
            "kind": "answer",
            "resolved_by": "peer",
            "body": "Settled.",
        }
    )
    assert "do NOT send a polite acknowledgement" in resolved_payload

    question_payload = format_room_message_payload(
        {"id": 13, "thread_id": 13, "round_no": 1, "sender_seat": "lane_a", "kind": "question", "body": "Which port?"}
    )
    assert "Reply directly in the room via `looper_room_post`" in question_payload
    assert "Convergence reminder" not in question_payload

    round4_payload = format_room_message_payload(
        {"id": 14, "thread_id": 13, "round_no": 4, "sender_seat": "lane_a", "kind": "question", "body": "Still mismatched?"}
    )
    assert "Convergence reminder (round 4)" in round4_payload
    assert "resolved=true" in round4_payload

    round4_resolved = format_room_message_payload(
        {
            "id": 15,
            "thread_id": 13,
            "round_no": 4,
            "sender_seat": "lane_a",
            "kind": "info",
            "resolved_by": "peer",
            "body": "Aligned.",
        }
    )
    assert "Convergence reminder" not in round4_resolved


def test_deliver_room_message_respects_wake_idle_and_ended_tasks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        pool = LiveWorkerPool(runtime_root=tmp_path)
        monkeypatch.setattr(lw_mod.db_room, "mark_read", lambda *_a, **_kw: asyncio.sleep(0))

        # 1. Working + can_steer=True with wake_idle=False -> steers inline (zero extra turn)
        s_steer = _StubSession(can_steer=True)
        h_steer = _LiveHandle(
            dispatch_id="lw-steer",
            task_id="task-1",
            manager_id="mgr",
            seat_key="seat_steer",
            role_kind="work",
            role_key="worker",
            session=s_steer,  # type: ignore[arg-type]
            prompt_signature="sig",
            run_id="live-lw-steer",
            work_dir=str(tmp_path),
            state="working",
        )
        pool._handles["lw-steer"] = h_steer
        pool._by_seat[("task-1", "seat_steer")] = "lw-steer"

        msg = {"id": 101, "thread_id": 101, "round_no": 2, "sender_seat": "peer", "kind": "info", "body": "Confirmed."}
        res = await pool.deliver_room_message("task-1", "seat_steer", msg, wake_idle=False)
        assert res == "steered"
        assert len(s_steer.steers) == 1

        # 2. Working + can_steer=False with wake_idle=False -> suppressed (NOT queued or ignored)
        s_nosteer = _StubSession(can_steer=False)
        h_nosteer = _LiveHandle(
            dispatch_id="lw-nosteer",
            task_id="task-1",
            manager_id="mgr",
            seat_key="seat_nosteer",
            role_kind="work",
            role_key="worker",
            session=s_nosteer,  # type: ignore[arg-type]
            prompt_signature="sig",
            run_id="live-lw-nosteer",
            work_dir=str(tmp_path),
            state="working",
        )
        pool._handles["lw-nosteer"] = h_nosteer
        pool._by_seat[("task-1", "seat_nosteer")] = "lw-nosteer"

        res2 = await pool.deliver_room_message("task-1", "seat_nosteer", msg, wake_idle=False)
        assert res2 == "suppressed"
        assert len(h_nosteer.pending_prompts) == 0

        # 3. Idle handle with wake_idle=False -> suppressed (does NOT launch turn)
        h_nosteer.state = "idle"
        res3 = await pool.deliver_room_message("task-1", "seat_nosteer", msg, wake_idle=False)
        assert res3 == "suppressed"
        assert h_nosteer.state == "idle"
        assert h_nosteer.turn_task is None

        # 4. Cold/released seat (no handle) with wake_idle=False -> suppressed
        pool._by_seat[("task-1", "seat_cold")] = "lw-cold"
        res_cold = await pool.deliver_room_message("task-1", "seat_cold", msg, wake_idle=False)
        assert res_cold == "suppressed"

        # 5. Ended task -> ignored even when wake_idle=True (genuine delivery failure)
        pool._mark_task_ended("task-1")
        res4 = await pool.deliver_room_message("task-1", "seat_nosteer", msg, wake_idle=True)
        assert res4 == "ignored"

    asyncio.run(_run())


def test_cancelled_turn_records_model_session_and_structured_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        pool = LiveWorkerPool(runtime_root=tmp_path)
        finished_calls: list[dict[str, Any]] = []

        async def _fake_start_record(**_kw: Any) -> int:
            return 9001

        async def _fake_finish_record(record_id: int, **kw: Any) -> None:
            finished_calls.append({"record_id": record_id, **kw})

        async def _fake_append_events(*_a: Any, **_kw: Any) -> None:
            return None

        async def _fake_list_dispatches(*, task_id: str | None = None, **_kw: Any) -> list[dict[str, Any]]:
            if task_id == "task-cancel":
                return [{"id": "lw-cancel", "state": "working", "keep_open": False, "worktree_mode": "shared"}]
            return []

        async def _fake_update_dispatch(did: str, fields: dict[str, Any]) -> dict[str, Any]:
            return {"id": did, **fields}

        monkeypatch.setattr(lw_mod.db_llm_records, "start_record", _fake_start_record)
        monkeypatch.setattr(lw_mod.db_llm_records, "finish_record", _fake_finish_record)
        monkeypatch.setattr(lw_mod.db_llm_records, "append_events", _fake_append_events)
        monkeypatch.setattr(lw_mod.db_live_workers, "list_dispatches", _fake_list_dispatches)
        monkeypatch.setattr(lw_mod.db_live_workers, "update_dispatch", _fake_update_dispatch)

        gate = asyncio.Event()
        session = _StubSession(gate=gate, session_id="sess-cancel-42")
        handle = _LiveHandle(
            dispatch_id="lw-cancel",
            task_id="task-cancel",
            manager_id="mgr",
            seat_key="lane_a",
            role_kind="work",
            role_key="lane_a",
            session=session,  # type: ignore[arg-type]
            prompt_signature="sig",
            run_id="live-lw-cancel",
            work_dir=str(tmp_path),
            state="working",
            launch=SimpleNamespace(model="gpt-6.2-sol"),
        )
        pool._handles["lw-cancel"] = handle
        pool._by_seat[("task-cancel", "lane_a")] = "lw-cancel"
        handle.turn_task = asyncio.create_task(pool._run_turn_loop(handle, "initial prompt", 1))
        await asyncio.wait_for(session.turn_started.wait(), timeout=2.0)

        await pool.on_task_ended("task-cancel")

        assert len(finished_calls) == 1
        rec = finished_calls[0]
        assert rec["record_id"] == 9001
        assert rec["status"] == "interrupted"
        assert rec["model"] == "gpt-6.2-sol"
        assert rec["session_id"] == "sess-cancel-42"
        assert rec["error"] == "cancelled (task_ended)"
        assert session.stopped is True

    asyncio.run(_run())


def test_room_post_tool_schema_accepts_resolved_flag() -> None:
    from looper.agents.ops import room as room_ops

    ops = room_ops.RoomOps(RoomService(), url="http://127.0.0.1:0")
    token = ops.issue("task-1", Seat("lane_a", "lane_a", MemberKind.WORK, run="r1"), live_worker=True)
    listed = ops.listing(f"Bearer {token}")
    post_tool = next(t for t in listed if t["name"] == room_ops.POST)
    assert "resolved" in post_tool["inputSchema"]["properties"]
    assert post_tool["inputSchema"]["properties"]["resolved"]["type"] == "boolean"
    assert "do not send thank-you" in post_tool["description"]


def test_room_post_resolved_info_does_not_wake_idle_peer_and_round4_nudges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager
    from looper.agents import room as room_mod
    from looper.agents.project_execution import ProjectExecution, RoomLimits
    from looper.agents.room import Member, Presence, _Context

    async def _run() -> None:
        stored_rows: list[dict[str, Any]] = []
        deliver_calls: list[dict[str, Any]] = []
        next_id = [1]

        @asynccontextmanager
        async def _fake_tx(_task_id: str):
            yield object()

        async def _fake_count(_task_id: str, **_kw: Any) -> int:
            return len(stored_rows)

        async def _fake_messages(_task_id: str, **_kw: Any) -> list[dict[str, Any]]:
            return [dict(r) for r in stored_rows]

        async def _fake_add(task_id: str, **kw: Any) -> dict[str, Any]:
            mid = next_id[0]
            next_id[0] += 1
            tid = kw.get("thread_id")
            if tid is None and kw.get("assign_self_thread"):
                tid = mid
            row = {
                "id": mid,
                "task_id": task_id,
                "sender_seat": kw["sender_seat"],
                "sender_kind": kw["sender_kind"],
                "kind": kw["kind"],
                "body": kw["body"],
                "audience": list(kw.get("audience") or ()),
                "audience_all": bool(kw.get("audience_all", False)),
                "reply_to": kw.get("reply_to"),
                "thread_id": tid,
                "round_no": kw.get("round_no", 1),
                "delivery_state": kw.get("delivery_state", "pending"),
                "reason": kw.get("reason"),
                "resolved_by": None,
                "refs": kw.get("refs") or [],
            }
            stored_rows.append(row)
            return dict(row)

        async def _fake_resolve_thread(_task_id: str, thread_id: int, *, resolved_by: str, **_kw: Any) -> None:
            for r in stored_rows:
                if int(r.get("thread_id") or r["id"]) == thread_id and r.get("resolved_by") is None:
                    r["resolved_by"] = resolved_by

        async def _fake_noop(*_a: Any, **_kw: Any) -> Any:
            return None

        async def _fake_unread(*_a: Any, **_kw: Any) -> dict[str, int]:
            return {"for_you": 0, "other": 0}

        class _FakeLivePool:
            async def deliver_room_message(
                self,
                task_id: str,
                seat_key: str,
                message: dict[str, Any],
                *,
                wake_idle: bool = True,
            ) -> str:
                deliver_calls.append(
                    {"seat": seat_key, "kind": message["kind"], "round_no": message["round_no"], "wake_idle": wake_idle}
                )
                return "woken" if wake_idle else "ignored"

        svc = RoomService()
        svc.live_worker_pool = _FakeLivePool()
        monkeypatch.setattr(room_mod.db_room, "task_transaction", _fake_tx)
        monkeypatch.setattr(room_mod.db_room, "count", _fake_count)
        monkeypatch.setattr(room_mod.db_room, "messages", _fake_messages)
        monkeypatch.setattr(room_mod.db_room, "add", _fake_add)
        monkeypatch.setattr(room_mod.db_room, "resolve_thread", _fake_resolve_thread)
        monkeypatch.setattr(room_mod.db_room, "update_delivery", _fake_noop)
        monkeypatch.setattr(room_mod.db_room, "open_watches", lambda *_a, **_kw: asyncio.sleep(0, result=[]))
        monkeypatch.setattr(svc, "_unread", _fake_unread)
        monkeypatch.setattr(svc, "_publish_room_message", lambda *_a, **_kw: None)
        monkeypatch.setattr(svc, "_wake_planner", lambda *_a, **_kw: None)
        monkeypatch.setattr(svc, "_wake_inboxes", lambda *_a, **_kw: None)

        execution = ProjectExecution(room_ping_pong_rounds=6)
        members = (
            Member("lane_a", "lane_a", MemberKind.WORK, "s1", "running", Presence.ONLINE),
            Member("lane_b", "lane_b", MemberKind.WORK, "s2", "completed", Presence.OFFLINE),
        )
        ctx = _Context({"id": "task-pp", "coordinator_mode": "employee"}, execution, members)
        monkeypatch.setattr(svc, "_context", lambda _tid: asyncio.sleep(0, result=ctx))

        seat_a = Seat("lane_a", "lane_a", MemberKind.WORK)
        seat_b = Seat("lane_b", "lane_b", MemberKind.WORK)

        # 1. Question wakes idle peer normally
        r1 = await svc.post("task-pp", seat_a, kind="question", body="@lane_b check timeout?", to=["lane_b"])
        assert deliver_calls[-1]["wake_idle"] is True
        assert "convergence_nudge" not in r1

        # 2. Rounds 2, 3, 4 on the same open thread (via @mention without reply_to)
        r2 = await svc.post("task-pp", seat_b, kind="info", body="@lane_a timeout is 30s.", to=["lane_a"])
        assert deliver_calls[-1]["wake_idle"] is False
        assert "convergence_nudge" not in r2

        r3 = await svc.post("task-pp", seat_a, kind="info", body="@lane_b checking retry budget.", to=["lane_b"])
        assert deliver_calls[-1]["wake_idle"] is False
        assert "convergence_nudge" not in r3

        r4 = await svc.post("task-pp", seat_b, kind="info", body="@lane_a retry budget is 3.", to=["lane_a"])
        assert deliver_calls[-1]["wake_idle"] is False
        assert "convergence_nudge" in r4
        assert "round 4" in r4["convergence_nudge"]
        assert "resolved=true" in r4["convergence_nudge"]
        assert not r4.get("circuit_broken")

        # 3. Closing with resolved=True does NOT wake idle peer and resolves thread
        r5 = await svc.post(
            "task-pp",
            seat_a,
            kind="info",
            body="@lane_b aligned, closing thread.",
            to=["lane_b"],
            resolved=True,
        )
        assert r5.get("resolved_by") == "peer"
        assert deliver_calls[-1]["wake_idle"] is False
        assert not r5.get("circuit_broken")

    asyncio.run(_run())


def test_render_system_prompt_includes_no_polite_closing_reply_guidance() -> None:
    prompt = lw_mod._render_system_prompt(
        seat_key="lane_a",
        role_kind="work",
        role_key="worker",
        role_charter="",
        owned_paths=(),
        worktree_mode="shared",
    )
    assert "resolved=true" in prompt
    assert "do NOT send thank-you" in prompt
