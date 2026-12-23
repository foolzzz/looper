"""Tests for legacy task restart employee cutover, IM delivery=steer, orphan bubble fix, and WAL inbox."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import chat_settings, live_workers as live_workers_mod, mid_turn_input, operator_identity, projects, session_routing
from looper.agents.channels.lark_inbox import LarkInbox
from looper.agents.channels.status_line import StatusKind, StatusLines, status_kind
from looper.agents.channels.telegram_inbox import TelegramInbox
from looper.agents.channels.web import WebChannelAdapter
from looper.agents.message import (
    MANAGER_ADDRESS,
    TASK_ROUTER_ADDRESS,
    AgentAddress,
    MessageEnvelope,
    MessageType,
    channel_address,
    manager_address,
)
from looper.agents.mid_turn_input import MidTurnInputs
from looper.agents.ops import Turn, TurnOrigin
from looper.agents.runtimes import Capability, MidTurnInput
from looper.agents.session_routing import task_key
from looper.agents.tiers.turn_token import TurnPhase, TurnToken
from tests.db_support import DSN, run_db


# --- 1. Legacy planner task restart/start_over auto-cutover to employee ---


@pytest.mark.parametrize("action,expected_stop_action", [("restart", "release"), ("start_over", "kill")])
def test_control_task_auto_switches_legacy_planner_to_employee_on_restart_and_start_over(
    monkeypatch: pytest.MonkeyPatch, action: str, expected_stop_action: str,
) -> None:
    from looper.agents import failure_handling
    from looper.agents.ops import optional_capabilities
    from looper.db import live_workers as db_live_workers, tasks as db_tasks

    tid = "task-legacy-1"
    task_row = {
        "id": tid,
        "status": "stopped",
        "work_dir": "/tmp/example-workspace",
        "coordinator_mode": "planner",
        "coordinator_session_key": None,
        "workflow": None,
        "manager_id": "manager",
        "title": "Legacy Task",
        "requirement": "Finish migration",
        "run_no": 2,
    }
    set_coord = AsyncMock()
    reset_restart = AsyncMock(return_value=True)
    stop_workers = AsyncMock()
    operator_reset = AsyncMock()
    published: list[MessageEnvelope] = []

    class _Bus:
        def has_pending_task_start(self, _task_id: str) -> bool:
            return False

        async def publish(self, env: MessageEnvelope) -> None:
            published.append(env)

    monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value=dict(task_row)))
    monkeypatch.setattr(db_tasks, "reset_task_for_restart", reset_restart)
    monkeypatch.setattr(db_live_workers, "set_task_coordinator", set_coord)
    monkeypatch.setattr(live_workers_mod, "default_coordinator_mode", AsyncMock(return_value="employee"))
    monkeypatch.setattr(optional_capabilities, "desktop_revoke_on_background", AsyncMock())
    monkeypatch.setattr(
        failure_handling,
        "get_service",
        lambda: SimpleNamespace(mode=SimpleNamespace(value="act"), operator_reset=operator_reset),
    )

    lw = SimpleNamespace(stop_workers=stop_workers, scheduler=None)

    asyncio.run(
        projects.control_task(
            tid,
            action,
            _Bus(),
            channel_address("web", "channel-web"),
            operator_actor="operator:test",
            live_workers=lw,
        )
    )

    expected_key = task_key(tid).text
    set_coord.assert_awaited_once_with(tid, coordinator_mode="employee", coordinator_session_key=expected_key)
    operator_reset.assert_awaited_once_with(tid, operator=True, actor="operator:test")
    stop_workers.assert_awaited_once_with(task_id=tid, action=expected_stop_action)
    reset_restart.assert_awaited_once_with(
        tid,
        keep_steps=(action != "start_over"),
        expected_status="stopped",
        status="executing",
        phase="pending",
        notify=False,
    )
    assert len(published) == 1
    assert published[0].message_type is MessageType.USER_MESSAGE
    assert published[0].metadata["target_session_key"] == expected_key
    assert published[0].metadata["live_worker_wake"] == {"task_id": tid, "reason": action}


@pytest.mark.parametrize(
    "case,action,status,workflow,default_mode,has_lw,expected_msg_type",
    [
        ("stop_stays_planner", "stop", "executing", None, "employee", True, MessageType.TASK_STOP),
        ("cancel_stays_planner", "cancel", "executing", None, "employee", True, MessageType.TASK_CANCEL),
        ("workflow_stays_planner", "restart", "failed", "wf-custom", "employee", True, MessageType.TASK_RESTART),
        ("planner_default_stays_planner", "restart", "stopped", None, "planner", True, MessageType.TASK_RESTART),
        ("no_live_workers_stays_planner", "start_over", "cancelled", None, "employee", False, MessageType.TASK_RESTART),
    ],
)
def test_control_task_does_not_auto_switch_in_excluded_cases(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    action: str,
    status: str,
    workflow: str | None,
    default_mode: str,
    has_lw: bool,
    expected_msg_type: MessageType,
) -> None:
    from looper.agents.ops import optional_capabilities
    from looper.db import live_workers as db_live_workers, tasks as db_tasks

    tid = f"task-{case}"
    task_row = {
        "id": tid,
        "status": status,
        "work_dir": "/tmp/example-workspace",
        "coordinator_mode": "planner",
        "coordinator_session_key": None,
        "workflow": workflow,
        "manager_id": "manager",
        "title": "Legacy Task",
        "requirement": "Do thing",
        "run_no": 1,
    }
    set_coord = AsyncMock()
    published: list[MessageEnvelope] = []

    class _Bus:
        def has_pending_task_start(self, _task_id: str) -> bool:
            return False

        async def publish(self, env: MessageEnvelope) -> None:
            published.append(env)

    monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value=dict(task_row)))
    monkeypatch.setattr(db_live_workers, "set_task_coordinator", set_coord)
    monkeypatch.setattr(live_workers_mod, "default_coordinator_mode", AsyncMock(return_value=default_mode))
    monkeypatch.setattr(optional_capabilities, "desktop_revoke_on_background", AsyncMock())
    monkeypatch.setattr(projects, "_live_workers_pool", None)

    lw = SimpleNamespace(stop_workers=AsyncMock(), scheduler=None) if has_lw else None

    asyncio.run(
        projects.control_task(
            tid,
            action,
            _Bus(),
            channel_address("web", "channel-web"),
            live_workers=lw,
        )
    )

    set_coord.assert_not_awaited()
    assert len(published) == 1
    assert published[0].target == TASK_ROUTER_ADDRESS
    assert published[0].message_type is expected_msg_type


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_control_task_legacy_planner_auto_cutover_persists_in_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents.live_workers import LiveWorkerPool
    from looper.db import live_workers as db_live_workers, projects as db_projects, tasks as db_tasks

    async def check(pool: Any) -> None:
        monkeypatch.delenv(live_workers_mod.DEFAULT_COORDINATOR_MODE_ENV, raising=False)
        proj = await db_projects.create_project(name="cutover-proj", work_dir=str(tmp_path))
        published: list[MessageEnvelope] = []

        class _Bus:
            def has_pending_task_start(self, _task_id: str) -> bool:
                return False

            async def publish(self, env: MessageEnvelope) -> None:
                published.append(env)

        lw_pool = LiveWorkerPool(runtime_root=tmp_path, bus=_Bus())
        projects.set_live_workers(lw_pool)
        try:
            created = await projects.create_task_core(
                {"project_id": proj["id"], "requirement": "Legacy restart check", "title": "Legacy Restart"},
                task_fields={"manager_id": "manager"},
            )
            tid = created["task_id"]
            # Simulate a pre-cutover stopped planner task.
            await db_live_workers.set_task_coordinator(tid, coordinator_mode="planner", coordinator_session_key=None)
            await db_tasks.update_task_status(tid, "stopped", notify=False)

            await projects.control_task(
                tid,
                "restart",
                _Bus(),
                channel_address("web", "channel-web"),
                live_workers=lw_pool,
            )
            row = await db_tasks.get_task(tid)
            assert row["coordinator_mode"] == "employee"
            assert row["coordinator_session_key"] == task_key(tid).text
            assert row["status"] == "executing"
            assert len(published) == 1 and published[0].message_type is MessageType.USER_MESSAGE
        finally:
            projects.set_live_workers(None)
            await lw_pool.stop_all()

    run_db(check, monkeypatch)


# --- 2. IM mid-turn delivery="steer" & orphan status bubble fix ---


class _FakeSteerableClaude:
    shares_bridge = False

    def __init__(self) -> None:
        self.written: list[tuple[str | None, str]] = []

    async def write_mid_turn(self, text: str, *, message_id: str | None = None) -> bool:
        self.written.append((message_id, text))
        return True


assert isinstance(_FakeSteerableClaude(), MidTurnInput)


def _make_im_envelope(
    channel: str,
    text: str,
    *,
    sender: str = "ou_operator",
    chat_id: str = "oc_dm_1",
    delivery: str | None = None,
) -> MessageEnvelope:
    if channel == "telegram":
        ctx: dict[str, Any] = {"chat_id": chat_id, "user_id": sender, "message_id": f"m-{text}"}
        source = AgentAddress("channel", "channel-telegram", "telegram")
    elif channel == "web":
        ctx = {"session_id": chat_id, "client_message_id": f"m-{text}"}
        source = channel_address("web", "channel-web")
    else:
        ctx = {"chat_id": chat_id, "chat_type": "p2p", "sender_id": sender, "message_id": f"m-{text}"}
        source = AgentAddress("channel", f"channel-{channel}", channel)
    payload: dict[str, Any] = {"text": text, "channel_context": ctx}
    if delivery is not None:
        payload["delivery"] = delivery
    return MessageEnvelope.create(
        source=source,
        target=MANAGER_ADDRESS,
        message_type=MessageType.USER_MESSAGE,
        payload=payload,
    )


def _build_fake_manager(claude: Any, *, capabilities: set[Capability]) -> tuple[Any, list[MessageEnvelope], list[MessageEnvelope]]:
    statuses: list[MessageEnvelope] = []
    dispatched: list[MessageEnvelope] = []

    class _Turns:
        def __init__(self) -> None:
            self._by_id: dict[str, TurnToken] = {}

        def find(self, msg_id: str) -> TurnToken | None:
            return self._by_id.get(msg_id)

        def register(self, env: MessageEnvelope) -> TurnToken:
            tok = TurnToken(
                message_id=env.message_id,
                client_message_id=env.message_id,
                channel=env.source.channel or "web",
                chat="oc_dm_1",
                received_at=datetime.now(timezone.utc),
                phase=TurnPhase.STARTING,
            )
            self._by_id[env.message_id] = tok
            return tok

    turns = _Turns()

    async def _send_status(
        original: MessageEnvelope,
        text: str,
        *,
        delta: bool = False,
        phase: bool = False,
        activity: str | None = None,
        tool: str | None = None,
        steer: str | None = None,
        merged_ack: bool = False,
    ) -> None:
        extra: dict[str, Any] = {
            k: v for k, v in (("activity", activity), ("tool", tool), ("steer", steer)) if v
        }
        if merged_ack:
            extra["merged_ack"] = True
        statuses.append(
            MessageEnvelope.create(
                source=manager_address("manager"),
                target=original.source,
                message_type=MessageType.STATUS_UPDATE,
                payload={"text": text, "delta": delta, "phase": phase, **extra},
                correlation_id=original.correlation_id,
                reply_to=original.message_id,
            )
        )

    session = SimpleNamespace(
        key="main",
        claude=claude,
        claude_runtime=SimpleNamespace(capabilities=capabilities, type="claude-code"),
        running_token=None,
    )
    router = SimpleNamespace(
        queued=lambda _s: False,
        dispatch=lambda _s, env: dispatched.append(env),
    )
    agent = SimpleNamespace(
        agent_id="manager",
        _running=True,
        _bus=None,
        ops=None,
        _turns=turns,
        _router=router,
        _persisted=set(),
        _runtime_root=Path("/tmp"),
        _sessions={"main": session},
        _session_now=lambda: session,
        _register_turn=turns.register,
        _persist_user=AsyncMock(),
        _send_status=_send_status,
        _send_reply=AsyncMock(),
    )
    return agent, statuses, dispatched


@pytest.mark.parametrize("channel", ["lark", "lark_bot", "telegram"])
def test_im_delivery_steer_merges_when_mid_turn_mode_off_and_emits_no_orphan_bubble(
    monkeypatch: pytest.MonkeyPatch, channel: str,
) -> None:
    monkeypatch.setattr(chat_settings, "_mid_turn_input_enabled", False, raising=False)
    monkeypatch.setattr(chat_settings, "_mid_turn_on_demand", False, raising=False)
    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value="ou_operator"))

    assert mid_turn_input.mode("manager") is mid_turn_input.MidTurnMode.OFF

    claude = _FakeSteerableClaude()
    agent, statuses, dispatched = _build_fake_manager(claude, capabilities={Capability.MID_TURN_INPUT})
    mid = MidTurnInputs(agent)
    session = agent._sessions["main"]

    first = _make_im_envelope(channel, "initial question")
    tok = agent._register_turn(first)
    tok.phase = TurnPhase.RUNNING
    session.running_token = tok

    prepared = SimpleNamespace(
        envelope=first,
        turn=Turn(channel=channel, chat="oc_dm_1", channel_id=first.source.agent_id,
                  message_id=first.message_id, envelope=first, sender="ou_operator", origin=TurnOrigin.USER),
        launch=SimpleNamespace(runtime=session.claude_runtime),
        session=session,
        delivery_followup=False,
    )

    async def _run() -> None:
        mid.open(tok, prepared, "initial question")
        followup = _make_im_envelope(channel, "also include latency", delivery="steer")
        claimed = await mid.merge(session, followup)
        assert claimed is True
        await asyncio.gather(*list(mid._tasks))

        assert len(claude.written) == 1
        assert claude.written[0][0] == followup.message_id
        assert "also include latency" in claude.written[0][1]
        assert dispatched == []

        # Status update carries merged_ack=True and phase=False so IM channels never open an orphan bubble.
        assert len(statuses) == 1
        status_env = statuses[0]
        assert status_env.payload["merged_ack"] is True
        assert status_env.payload["phase"] is False
        assert status_env.payload["steer"] == "merged"
        assert status_kind(status_env.payload) is StatusKind.IGNORED

        # StatusLines MUST NOT open any bubble for the merged acknowledgement.
        sent_bubbles: list[str] = []

        async def _send(_chat: str, text: str) -> str:
            sent_bubbles.append(text)
            return "om_orphan"

        async def _edit(_chat: str, _mid: str, _text: str) -> None:
            pass

        sl = StatusLines(channel=channel, send=_send, edit=_edit)
        await sl.update(followup.correlation_id, "oc_dm_1", status_env.payload)
        assert sent_bubbles == []
        assert sl.tracked() == 0

        # Web SSE still translates the status into agent.phase with steer=merged.
        assert WebChannelAdapter._envelope_to_sse_event(status_env) == {
            "kind": "agent.phase",
            "payload": {"label": "已并入当前回复", "steer": "merged"},
        }

    asyncio.run(_run())


@pytest.mark.parametrize(
    "case,channel,sender,text,delivery,caps",
    [
        ("im_without_steer_when_off", "lark", "ou_operator", "normal followup", None, {Capability.MID_TURN_INPUT}),
        ("im_explicit_queue", "telegram", "ou_operator", "queued followup", "queue", {Capability.MID_TURN_INPUT}),
        ("web_steer_when_off", "web", "ou_operator", "web steer", "steer", {Capability.MID_TURN_INPUT}),
        ("im_non_operator_steer", "lark", "ou_stranger", "hijack steer", "steer", {Capability.MID_TURN_INPUT}),
        ("im_command_steer", "telegram", "ou_operator", "/help", "steer", {Capability.MID_TURN_INPUT}),
        ("im_runtime_without_cap", "lark", "ou_operator", "steer no cap", "steer", set()),
    ],
)
def test_im_steer_negative_cases_preserve_existing_guards(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    channel: str,
    sender: str,
    text: str,
    delivery: str | None,
    caps: set[Capability],
) -> None:
    monkeypatch.setattr(chat_settings, "_mid_turn_input_enabled", False, raising=False)
    monkeypatch.setattr(chat_settings, "_mid_turn_on_demand", False, raising=False)
    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value="ou_operator"))

    claude = _FakeSteerableClaude()
    agent, _statuses, dispatched = _build_fake_manager(claude, capabilities=caps)
    mid = MidTurnInputs(agent)
    session = agent._sessions["main"]

    first_channel = "web" if channel == "web" else channel
    first = _make_im_envelope(first_channel, "first")
    tok = agent._register_turn(first)
    tok.phase = TurnPhase.RUNNING
    session.running_token = tok

    prepared = SimpleNamespace(
        envelope=first,
        turn=Turn(channel=first_channel, chat="oc_dm_1", channel_id=first.source.agent_id,
                  message_id=first.message_id, envelope=first, sender="ou_operator", origin=TurnOrigin.USER),
        launch=SimpleNamespace(runtime=session.claude_runtime),
        session=session,
        delivery_followup=False,
    )

    async def _run() -> None:
        mid.open(tok, prepared, "first")
        followup = _make_im_envelope(channel, text, sender=sender, delivery=delivery)
        claimed = await mid.merge(session, followup)
        if claimed:
            await asyncio.gather(*list(mid._tasks))
            assert dispatched == [followup]
        assert claude.written == []

    asyncio.run(_run())


# --- 3. SQLiteInbox WAL + NORMAL + busy_timeout ---


@pytest.mark.parametrize("kind", ["lark", "telegram"])
def test_sqlite_inbox_enables_wal_normal_and_busy_timeout(tmp_path: Path, kind: str) -> None:
    db_path = tmp_path / f"{kind}_inbox.sqlite3"

    async def _run() -> None:
        cls = LarkInbox if kind == "lark" else TelegramInbox
        inbox = await cls.open(db_path)
        try:
            def _pragmas() -> tuple[str, int, int]:
                jm = str(inbox._db.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                sync = int(inbox._db.execute("PRAGMA synchronous").fetchone()[0])
                busy = int(inbox._db.execute("PRAGMA busy_timeout").fetchone()[0])
                return jm, sync, busy

            jm, sync, busy = await asyncio.get_running_loop().run_in_executor(inbox._executor, _pragmas)
            assert jm == "wal"
            assert sync == 1  # NORMAL
            assert busy == 5000

            # Write durable state, verify concurrent reader sees it and persistence survives reopen.
            if kind == "lark":
                await inbox.checkpoint(42.5)
            else:
                await inbox.polling_stopped(1700000000)

            reader = sqlite3.connect(db_path)
            try:
                if kind == "lark":
                    assert reader.execute("SELECT at FROM boundary WHERE id = 1").fetchone() == (42.5,)
                else:
                    assert reader.execute("SELECT stopped_at FROM polling WHERE id = 1").fetchone() == (1700000000,)
            finally:
                reader.close()
        finally:
            await inbox.close()

        reopened = await cls.open(db_path)
        try:
            if kind == "lark":
                assert reopened.boundary == 42.5
            else:
                assert reopened.previous_polling_stopped_at == 1700000000
        finally:
            await reopened.close()

    asyncio.run(_run())
