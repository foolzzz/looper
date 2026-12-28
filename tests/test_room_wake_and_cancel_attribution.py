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
        (MemberKind.WORK, {"kind": MessageKind.INFO.value, "reply_to": None, "round_no": 1}, False, True),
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

        # 2. Working + can_steer=False with wake_idle=False -> ignored (NOT queued)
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
        assert res2 == "ignored"
        assert len(h_nosteer.pending_prompts) == 0

        # 3. Idle handle with wake_idle=False -> ignored (does NOT launch turn)
        h_nosteer.state = "idle"
        res3 = await pool.deliver_room_message("task-1", "seat_nosteer", msg, wake_idle=False)
        assert res3 == "ignored"
        assert h_nosteer.state == "idle"
        assert h_nosteer.turn_task is None

        # 4. Ended task -> ignored even when wake_idle=True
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
