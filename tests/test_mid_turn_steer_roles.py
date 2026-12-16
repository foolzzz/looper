"""All-role mid-turn steer tests: custom Manager sessions, specialist Managers, Planners, and task Managers."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import chat_settings, chat_targets, mid_turn_input, projects, task_conversations_settings
from looper.agents.runtimes import Capability, MidTurnInput
from looper.agents.tiers import task_manager
from tests.test_api_v1_auth import _serving
from tests.test_api_v1_operator_chat_streams import post, prepare, state  # noqa: F401


@pytest.fixture
def enable_steer(monkeypatch):
    def apply(*, enabled: bool = False, on_demand: bool = True):
        monkeypatch.setattr(chat_settings, "_mid_turn_input_enabled", enabled)
        monkeypatch.setattr(chat_settings, "_mid_turn_on_demand", on_demand)
    apply()
    return apply


class _SteerableResident:
    def __init__(self, *, started: bool = True, write_result: bool = True) -> None:
        self.started = started
        self.write_result = write_result
        self.written: list[tuple[str, str]] = []

    async def write_mid_turn(self, text: str, *, message_id: str) -> bool:
        self.written.append((message_id, text))
        return self.write_result

    async def stop(self, **_kwargs) -> None:
        self.started = False


assert isinstance(_SteerableResident(), MidTurnInput)


class _NonSteerableResident:
    def __init__(self, *, started: bool = True) -> None:
        self.started = started

    async def stop(self, **_kwargs) -> None:
        self.started = False


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.phases: list[tuple[str, str | None]] = []
        self.finals: list[tuple[str, str, bool]] = []

    async def delta(self, text: str) -> None:
        pass

    async def tool(self, record) -> None:
        pass

    async def phase(self, label: str, *, steer: str | None = None) -> None:
        self.phases.append((label, steer))

    async def event(self, kind, payload) -> None:
        name = kind.value if hasattr(kind, "value") else str(kind)
        self.events.append((name, dict(payload)))

    async def final(self, text: str, outcome: str, *, ephemeral: bool = False) -> None:
        self.finals.append((text, outcome, ephemeral))


def test_can_steer_checks_the_running_custom_operator_session_not_main(enable_steer):
    main_session = SimpleNamespace(
        running_token=None,
        claude_runtime=SimpleNamespace(capabilities=frozenset()),
        claude=_NonSteerableResident(),
    )
    custom_token = SimpleNamespace(message_id="msg-custom-1")
    custom_session = SimpleNamespace(
        running_token=custom_token,
        claude_runtime=SimpleNamespace(capabilities=frozenset({Capability.MID_TURN_INPUT})),
        claude=_SteerableResident(),
    )
    agent = SimpleNamespace(
        agent_id="manager",
        _sessions={"main": main_session, "operator:session-custom": custom_session},
        _session_now=lambda: main_session,
    )

    assert mid_turn_input.can_steer(agent) is False
    assert mid_turn_input.can_steer(agent, token=custom_token) is True


def test_operator_chat_send_forwards_steer_for_custom_manager_session_and_task(tmp_path, state, enable_steer, monkeypatch):
    from looper.db import operator_sessions, tasks

    monkeypatch.setattr(chat_targets.db_managers, "get_manager", AsyncMock(return_value={"deleted_at": None}))
    monkeypatch.setattr(operator_sessions, "get", AsyncMock(return_value={"state": "active"}))
    monkeypatch.setattr(tasks, "get_task", AsyncMock(return_value={"task_id": "t-1", "status": "draft", "manager_id": "manager"}))
    monkeypatch.setattr(task_conversations_settings, "enabled", lambda: True)
    monkeypatch.setattr(task_conversations_settings, "manager_answers", lambda: True)

    submitted: list[tuple[str, str, str | None]] = []

    class _FakePool:
        async def submit(self, task_id, text, *, message_id, sink, history=(), delivery=None):
            submitted.append((task_id, text, delivery))
            await sink.final("ok", "answered")

    monkeypatch.setattr(task_manager, "current_pool", lambda: _FakePool())

    from looper.db import chat as db_chat, task_chat as db_task_chat

    monkeypatch.setattr(db_chat, "claim_thread", AsyncMock())
    monkeypatch.setattr(db_task_chat, "claim_user_message", AsyncMock(return_value="new"))
    monkeypatch.setattr(db_task_chat, "recent", AsyncMock(return_value=[]))

    async def _run():
        async with _serving(tmp_path) as server:
            prepare(server, state)
            status_mgr, _, body_mgr = await post(server, "send", {
                "text": "custom session steer",
                "session_id": "session-custom-9",
                "message_id": "m-custom-1",
                "target": {"kind": "manager", "id": "manager-ops"},
                "delivery": "steer",
            })
            assert status_mgr == 200 and body_mgr["result"]["correlation_id"]

            status_task, _, body_task = await post(server, "send", {
                "text": "task steer",
                "session_id": "task-chat:t-1",
                "message_id": "m-task-1",
                "target": {"kind": "task", "task_id": "t-1"},
                "delivery": "steer",
            })
            assert status_task == 200 and body_task["result"]["correlation_id"]

    asyncio.run(_run())
    assert state.published[0].payload["delivery"] == "steer"
    assert submitted == [("t-1", "task steer", "steer")]


def test_task_manager_pool_live_steer_merges_and_settles_with_active_turn(tmp_path, enable_steer, monkeypatch):
    monkeypatch.setattr(task_manager, "_off_reason", lambda: None)

    async def _run():
        pool = task_manager.TaskManagerPool(tmp_path, "claude", max_resident=lambda: 2)
        try:
            agent = pool.agent("t-live")
            resident = _SteerableResident(started=True, write_result=True)
            agent.resident = resident

            release = asyncio.Event()

            async def fake_turn(req):
                req.admitted.set_result(task_manager.Submitted("started"))
                await release.wait()
                req.final_outcome = "answered"
                await req.sink.final("combined answer", "success")

            agent.turn = fake_turn

            sink_a = _RecordingSink()
            sink_steer = _RecordingSink()

            first = await pool.submit("t-live", "turn A", message_id="m-a", sink=sink_a)
            assert first.state == "started"

            steered = await pool.submit("t-live", "urgent note", message_id="m-s", sink=sink_steer, delivery="steer")
            assert steered.state == "started"
            assert len(resident.written) == 1
            assert resident.written[0][0] == "m-s"
            assert "urgent note" in resident.written[0][1]
            assert sink_steer.phases == [("已并入当前回复", "merged")]

            release.set()
            await asyncio.sleep(0.05)

            assert sink_a.finals == [("combined answer", "success", False)]
            assert sink_steer.finals == [(mid_turn_input.MERGED_REPLY, "answered", True)]
        finally:
            pool._ticker.cancel()
            await asyncio.gather(pool._ticker, return_exceptions=True)

    asyncio.run(_run())


def test_task_manager_pool_steer_falls_back_to_priority_front_queue_when_runtime_cannot_steer(
    tmp_path, enable_steer, monkeypatch
):
    monkeypatch.setattr(task_manager, "_off_reason", lambda: None)

    async def _run():
        pool = task_manager.TaskManagerPool(tmp_path, "claude", max_resident=lambda: 2)
        try:
            agent = pool.agent("t-queue")
            agent.resident = _NonSteerableResident(started=True)

            release = asyncio.Event()
            order: list[str] = []

            async def fake_turn(req):
                order.append(req.message_id)
                if not req.admitted.done():
                    req.admitted.set_result(task_manager.Submitted("started"))
                if req.message_id == "m-1":
                    await release.wait()
                req.final_outcome = "answered"
                await req.sink.final(f"done {req.message_id}", "success")

            agent.turn = fake_turn

            sink1, sink2, sink_steer = _RecordingSink(), _RecordingSink(), _RecordingSink()
            assert (await pool.submit("t-queue", "first", message_id="m-1", sink=sink1)).state == "started"
            assert (await pool.submit("t-queue", "normal queued", message_id="m-2", sink=sink2)).state == "queued"

            # Steer on a runtime without MidTurnInput falls back to priority front (position 1 ahead of m-2).
            res = await pool.submit("t-queue", "urgent steer", message_id="m-steer", sink=sink_steer, delivery="steer")
            assert res.state == "queued"
            assert sink_steer.phases == [("已排队", "queued")]
            assert sink_steer.events[0][0] == "queued"
            assert sink_steer.events[0][1]["position"] == 1

            release.set()
            for _ in range(20):
                if len(order) == 3:
                    break
                await asyncio.sleep(0.02)
            assert order == ["m-1", "m-steer", "m-2"]
        finally:
            pool._ticker.cancel()
            await asyncio.gather(pool._ticker, return_exceptions=True)

    asyncio.run(_run())
