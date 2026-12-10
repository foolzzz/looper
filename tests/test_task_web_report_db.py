"""A web task's reports land in the chat thread it was asked in, after its answer stream has ended. Runs only
when LOOPER_TEST_DATABASE_URL points at a disposable database."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from looper.agents.channels.web import WebChannelAdapter
from looper.agents.message import MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS, channel_address
from looper.agents.ops import Turn
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig
from tests.db_support import DSN, run_db
from tests.test_ops_tasks_db import LARK, _Chat, _project

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

WEB = channel_address("web", "channel-web")


async def _create(chat: _Chat, *, web: bool) -> dict[str, Any]:
    if web:
        envelope = MessageEnvelope.create(
            source=WEB, target=WEB, message_type=MessageType.USER_MESSAGE,
            payload={"text": "确认", "channel_context": {"session_id": "s-web"}},
            correlation_id="c-web", metadata={"origin_channel_id": "channel-web"})
        turn = Turn(channel="web", chat="s-web", message_id=envelope.message_id, envelope=envelope)
        chat.notes.append(chat.ops.begin_turn(turn))
        try:
            return await chat.ops.call("looper_task_create", {"requirement": "build", "title": "计算器", "project": "calc"})
        finally:
            chat.ops.end_turn(turn)
    (answer,) = await chat.say("确认", ("looper_task_create", {"requirement": "build", "title": "计算器", "project": "calc"}))
    return answer


def test_create_records_the_web_thread_for_every_managers_web_task(monkeypatch: pytest.MonkeyPatch,
                                                                  tmp_path: Path) -> None:
    from looper.db import tasks
    from tests.test_scenario_manager_tools_db import _definition, _scoped_chat
    from tests.test_managers_schema_db import _manager

    async def test(pool: Any) -> None:
        await _project(pool)
        await _manager(pool, "review", tools="all")
        chat = _scoped_chat(tmp_path, await _definition(pool))
        web = await _create(chat, web=True)
        lark = await _create(chat, web=False)
        assert (await tasks.get_task(web["result"]["task_id"], pool=pool))["origin_thread"] == "s-web"
        assert (await tasks.get_task(lark["result"]["task_id"], pool=pool))["origin_thread"] is None
        default = await _create(_Chat(tmp_path), web=True)
        assert (await tasks.get_task(default["result"]["task_id"], pool=pool))["origin_thread"] == "s-web"

    run_db(test, monkeypatch)


async def _create_for_client(chat: _Chat, client: dict[str, Any], session: str) -> dict[str, Any]:
    """The Manager's ``looper_task_create`` in a turn for a message that came through loopercli."""
    envelope = MessageEnvelope.create(
        source=WEB, target=WEB, message_type=MessageType.USER_MESSAGE,
        payload={"text": "please build it", "channel_context": {"session_id": session, "client": client}},
        correlation_id="c-cli", metadata={"origin_channel_id": "channel-web"})
    turn = Turn(channel="web", chat=session, message_id=envelope.message_id, envelope=envelope,
                client_id=client["id"], client_name=client["name"])
    chat.notes.append(chat.ops.begin_turn(turn))
    try:
        return await chat.ops.call("looper_task_create", {"requirement": "build", "title": "计算器", "project": "calc"})
    finally:
        chat.ops.end_turn(turn)


def _report(kind: MessageType, payload: dict[str, Any], **meta: Any) -> MessageEnvelope:
    return MessageEnvelope.create(
        source=TASK_ROUTER_ADDRESS, target=channel_address("web"), message_type=kind, payload=payload,
        correlation_id="c1", metadata={"origin_channel_id": "channel-web", "origin_thread": "s-web",
                                       "task_title": "计算器", **meta})


async def _relay(manager: ManagerAgent, adapter: WebChannelAdapter, envelope: MessageEnvelope) -> list[Any]:
    """Hand the report to the Manager and deliver what it publishes to the web channel."""
    bus = manager._bus
    queue = bus.get_queue("channel-web")
    before = queue.qsize()
    if envelope.message_type == MessageType.TASK_ACCEPTED:
        await manager._handle_task_accepted(envelope)
    else:
        await manager._handle_goal_status(envelope)
    receipts = []
    for _ in range(queue.qsize() - before):
        receipts.append(await adapter.deliver(queue.get_nowait()))
    return receipts


@pytest.mark.parametrize("kind,payload,expected", [
    (MessageType.TASK_ACCEPTED, {"step_count": 3}, "3"),
    (MessageType.GOAL_STATUS, {"status": "executing", "phase_text": "Review ready"}, "Review ready"),
    (MessageType.GOAL_STATUS, {"status": "waiting_user", "summary": "进度更新: 1 等待用户"}, "1 等待用户"),
    (MessageType.GOAL_STATUS, {"status": "completed", "summary": "done\n\nWorkflow delivery summary",
                              "delivery_summary": "Workflow delivery summary"}, "done\n\nWorkflow delivery summary"),
], ids=["accepted", "phase", "user-gate", "completed"])
def test_default_manager_task_reports_after_the_answer_ended_reach_the_thread(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: MessageType, payload: dict[str, Any], expected: str,
) -> None:
    from looper.agents.tiers.task import Task, TaskRouter
    from looper.db import chat as db_chat, tasks

    async def test(pool: Any) -> None:
        await _project(pool)
        chat = _Chat(tmp_path)
        bus = chat.bus
        adapter = WebChannelAdapter()
        adapter._bus = bus
        manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        manager._bus = bus
        await db_chat.claim_thread("s-web", "manager", pool=pool)
        await db_chat.save_message(session_id="s-web", message_id="m0", role="user", content="go", pool=pool)
        await adapter.handle_user_message(text="go", session_id="s-web", message_id="m0")
        envelope = bus.get_queue("manager").get_nowait()
        turn = Turn(channel="web", chat="s-web", message_id=envelope.message_id, envelope=envelope)
        chat.ops.begin_turn(turn)
        try:
            created = await chat.ops.call("looper_task_create", {
                "requirement": "build", "title": "计算器", "project": "calc"})
        finally:
            chat.ops.end_turn(turn)
        assert created["status"] == "ok", created
        task_id = created["result"]["task_id"]
        task = await tasks.get_task(task_id, pool=pool)
        assert task["client_id"] is None

        # The asking message's stream delivered its answer and was dropped.
        assert (await adapter.deliver(MessageEnvelope.create(
            source=manager.agent_address, target=WEB, message_type=MessageType.AGENT_REPLY,
            payload={"text": "Task created"}, correlation_id=envelope.correlation_id))).success
        async for _ in adapter.iter_sse_events(envelope.correlation_id):
            pass
        assert not adapter._sse_queues

        live = adapter.iter_chat_events("s-web")  # a page open before the end
        router = TaskRouter(runtime_root=tmp_path)
        router._bus = bus
        router._tasks[task_id] = Task.from_row(task_id, task)
        report = MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS, message_type=kind,
            payload={"task_id": task_id, "run_no": task["run_no"], **payload}, correlation_id=envelope.correlation_id,
            metadata={"origin_channel_id": task["origin_channel_id"]})
        if kind == MessageType.TASK_ACCEPTED:
            await router._handle_task_accepted(report)
        else:
            await router._handle_planner_status(report)
        (receipt,) = await _relay(manager, adapter, bus.get_queue("manager").get_nowait())
        assert receipt.success, receipt.error
        texts = [m["content"] for m in await db_chat.list_messages("s-web", pool=pool) if m["role"] == "assistant"]
        assert len(texts) == 2 and expected in texts[1]
        if "delivery_summary" in payload:
            assert texts[1].count(payload["delivery_summary"]) == 1
        pushed = await asyncio.wait_for(live.__anext__(), 2)
        assert pushed["kind"] == "chat.message" and pushed["payload"]["content"] == texts[1]
        await live.aclose()

        # A page opened after the end gets nothing pushed; a refresh reads the stored messages.
        late = adapter.iter_chat_events("s-web", heartbeat=0.1)
        assert (await late.__anext__())["kind"] == "heartbeat"
        await late.aclose()

    run_db(test, monkeypatch)


@pytest.mark.parametrize("source", ["cli", "web-without-session"])
def test_a_task_without_a_chat_session_posts_no_chat_messages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str,
) -> None:
    from looper.agents.api_v1 import OPERATOR
    from looper.agents.ops.clients import ClientOps
    from looper.db import chat as db_chat, tasks

    async def test(pool: Any) -> None:
        await _project(pool)
        chat = _Chat(tmp_path)
        arguments = {"requirement": "build", "title": "计算器", "project": "calc"}
        if source == "cli":
            created = await ClientOps(chat.ops.platform).call(OPERATOR, "default", "looper_task_create", arguments)
        else:
            envelope = _report(MessageType.USER_MESSAGE, {"text": "go", "channel_context": {}}, origin_thread=None)
            turn = Turn(channel="web", chat=None, message_id=envelope.message_id, envelope=envelope)
            chat.ops.begin_turn(turn)
            try:
                created = await chat.ops.call("looper_task_create", arguments)
            finally:
                chat.ops.end_turn(turn)
        assert created["status"] == "ok", created
        task_id = created["result"]["task_id"]
        task = await tasks.get_task(task_id, pool=pool)
        assert task["origin_thread"] is None
        manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        manager._bus = chat.bus
        adapter = WebChannelAdapter()
        for payload in ({"status": "executing", "phase_text": "Review ready"},
                        {"status": "waiting_user", "summary": "Waiting for the user"},
                        {"status": "completed", "summary": "done", "delivery_summary": "Workflow delivery summary"}):
            report = _report(MessageType.GOAL_STATUS, payload, origin_channel_id=task["origin_channel_id"],
                             origin_thread=task["origin_thread"])
            receipts = await _relay(manager, adapter, report)
            assert len(receipts) == (0 if source == "cli" else 1)
            assert all(not receipt.success for receipt in receipts)
        assert await pool.fetchval("SELECT count(*) FROM chat_messages") == 0
        assert await db_chat.list_messages("s-web", pool=pool) == []

    run_db(test, monkeypatch)


def test_a_status_without_a_thread_is_a_stream_status_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents.bus import MessageBus
    from looper.db import chat as db_chat

    async def test(pool: Any) -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = WebChannelAdapter()
        adapter._bus = bus
        manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        manager._bus = bus
        status = _report(MessageType.GOAL_STATUS, {"task_id": "t", "goal_id": "g", "status": "executing",
                                                   "summary": "half"}, origin_thread=None)
        # No stream: dropped, nothing stored.
        (receipt,) = await _relay(manager, adapter, status)
        assert not receipt.success and "no active SSE stream" in (receipt.error or "")
        # An open stream gets it as a status.
        adapter._sse_queues["c1"] = asyncio.Queue()
        (receipt,) = await _relay(manager, adapter, status)
        assert receipt.success
        assert (await adapter._sse_queues["c1"].get())["kind"] == "agent.phase"
        assert await db_chat.list_messages("s-web", pool=pool) == []

    run_db(test, monkeypatch)


def test_a_handed_over_final_report_reaches_the_thread(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents.bus import MessageBus
    from looper.db import chat as db_chat

    async def test(pool: Any) -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = WebChannelAdapter()
        adapter._bus = bus
        manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        manager._bus = bus
        await _relay(manager, adapter, _report(
            MessageType.GOAL_STATUS, {"task_id": "t", "goal_id": "g", "status": "failed", "summary": "boom"},
            handed_over_from="manager-review"))
        texts = [m["content"] for m in await db_chat.list_messages("s-web", pool=pool)]
        assert texts == ["任务「计算器」失败：boom"]

    run_db(test, monkeypatch)


def test_a_task_a_client_asked_reports_into_its_conversation(monkeypatch: pytest.MonkeyPatch,
                                                              tmp_path: Path) -> None:
    from looper.agents.bus import MessageBus
    from looper.db import api_clients, chat as db_chat, tasks
    from tests.test_managers_schema_db import _manager
    from tests.test_scenario_manager_tools_db import _definition, _scoped_chat

    async def test(pool: Any) -> None:
        await _project(pool)
        await _manager(pool, "review", tools="all")
        row, _token = await api_clients.create("laptop", pool=pool)
        client = {"id": row["id"], "name": "laptop"}
        bus = MessageBus(runtime_root=tmp_path)
        adapter = WebChannelAdapter()
        adapter._bus = bus

        for manager_id, chat, session in (("manager-review", _scoped_chat(tmp_path, await _definition(pool)), "cli-s1"),
                                          ("manager", _Chat(tmp_path), "cli-s2")):
            await db_chat.claim_thread(session, manager_id, client_id=client["id"], pool=pool)
            created = await _create_for_client(chat, client, session)
            task_id = created["result"]["task_id"]
            task = await tasks.get_task(task_id, pool=pool)
            assert (task["client_id"], task["origin_thread"], task["manager_id"]) == (client["id"], session, manager_id)

            manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
            manager._bus = bus
            meta = {"origin_thread": task["origin_thread"]}
            await _relay(manager, adapter, _report(MessageType.TASK_ACCEPTED, {"task_id": task_id, "step_count": 2},
                                  **meta))
            await _relay(manager, adapter, _report(MessageType.GOAL_STATUS, {
                "task_id": task_id, "goal_id": "g", "status": "completed", "summary": "done"}, **meta))
            assert await db_chat.thread_owner(session, pool=pool) == manager_id
            texts = [m["content"] for m in await db_chat.list_messages(session, pool=pool) if m["role"] == "assistant"]
            assert texts == ["任务「计算器」已分解为 2 个步骤，开始执行。", "任务「计算器」已完成：done"]

    run_db(test, monkeypatch)


@pytest.mark.parametrize("path,status,cause,failure", [
    ("planner", "completed", "planner_end", None),
    ("planner", "failed", "planner_end", "planner_failed"),
    ("steps", "failed", "planner_end", "steps_failed"),
    ("error", "failed", "planner_end", "error"),
    ("invalid", "failed", "planner_end", "planner_failed"),
    ("budget", "failed", "task_budget", "task_budget"),
    ("stop", "stopped", "user_stop", None),
    ("user", "cancelled", "user_cancel", None),
    ("manager", "cancelled", "manager_cancel", None),
    ("teardown", "completed", "teardown", None),
])
def test_task_terminal_paths_record_one_outcome(monkeypatch, tmp_path, path, status, cause, failure):
    from looper.agents.bus import MessageBus
    from looper.agents.tiers.task import Task, TaskRouter
    from looper.db import tasks

    async def test(pool):
        project = await _project(pool)
        await tasks.create_task(task_id="task-result", requirement="synthetic", project_id=project["id"],
                                status="running", work_dir=str(tmp_path), pool=pool)
        router = TaskRouter(runtime_root=tmp_path)
        router._bus = MessageBus(runtime_root=tmp_path)
        router._tasks["task-result"] = Task.from_row("task-result", await tasks.get_task("task-result", pool=pool))
        envelope = MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
            metadata={"cancel_by": path} if path in ("user", "manager") else {},
            payload={"task_id": "task-result", "run_no": 1, "status": status,
                     **({"fail_kind": "task_budget"} if path == "budget" else {}),
                     **({"outcome_failure_kind": failure} if path in ("steps", "error") else {}),
                     **({"outcome_failure_kind": "not-a-failure"} if path == "invalid" else {})})
        if path in ("planner", "budget", "steps", "error", "invalid"):
            await router._handle_planner_status(envelope)
        elif path == "stop":
            await router._handle_stop(envelope)
        elif path in ("user", "manager"):
            await router._handle_cancel(envelope)
        else:
            await router._teardown_task("task-result")
        await router._teardown_task("task-result")
        rows = await pool.fetch("SELECT run_no,outcome,stop_cause,failure_kind FROM task_outcomes")
        assert [tuple(row) for row in rows] == [(1, status, cause, failure)]
        await router._bus.shutdown()

    run_db(test, monkeypatch)


def test_restart_closes_attempts_before_incrementing_the_run(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    from looper.agents import attempts
    from looper.agents.bus import MessageBus
    from looper.agents.tiers.task import TaskRouter
    from looper.db import tasks

    async def test(pool):
        project = await _project(pool)
        await tasks.create_task(task_id="restart-task", requirement="Synthetic restart", project_id=project["id"],
                                status="stopped", work_dir=str(tmp_path), pool=pool)
        await pool.execute("INSERT INTO task_steps(id,task_id,step_index,instruction,step_key) "
                           "VALUES ('restart-step','restart-task',0,'Synthetic work','s1')")
        attempt_id = await attempts.dispatch_attempt("restart-task", "restart-step", "s1")
        router = TaskRouter(runtime_root=tmp_path)
        router._bus = MessageBus(runtime_root=tmp_path)
        monkeypatch.setattr(router, "_start", AsyncMock())
        try:
            await router._handle_restart(MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_RESTART,
                payload={"task_id": "restart-task"}))
            row = await pool.fetchrow("SELECT task_run_no,decision,failure_kind FROM step_attempts WHERE id=$1", attempt_id)
            assert tuple(row) == (1, "task_ended", "stopped")
            assert await pool.fetchval("SELECT run_no FROM tasks WHERE id='restart-task'") == 2
        finally:
            await router._bus.shutdown()

    run_db(test, monkeypatch)
