"""A research task does not post its end notice into a group chat.

The marker is the one stored on the task row. A direct chat still receives the
notice. The channel is the in-process bus; nothing reaches a real chat.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import research
from looper.agents.bus import MessageBus
from looper.agents.message import TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, planner_address
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig
from looper.agents.tiers.task import Task, TaskRouter

MARKER = research.marker(source_kind="intent", source_id="I-0001", budget_usd=3, created_via="test")
SUMMARY = "Research findings stay private."


def _router(tmp_path: Path) -> TaskRouter:
    router = TaskRouter(runtime_root=tmp_path, dashboard_url="http://looper.test")
    router._bus = SimpleNamespace(publish=AsyncMock())
    return router


def _row(*, group: bool, research: bool = True) -> dict[str, Any]:
    return {
        "requirement": "Read the code.", "goal_id": "calc", "work_dir": "/w", "project_id": "proj-1",
        "status": "running", "origin_channel_id": "channel-lark", "title": "read calc",
        "chat_id": "oc_team" if group else "ou_requester", "chat_kind": "chat" if group else "user",
        "chat_mention": "ou_requester" if group else None, "chat_group": group,
        "research": MARKER if research else None, "run_no": 1,
    }


def _sent(tmp_path: Path, *, group: bool, research: bool = True) -> list[tuple[Any, str]]:
    router = _router(tmp_path)
    task = Task.from_row("task-n1", _row(group=group, research=research))
    router._tasks[task.task_id] = task
    report = MessageEnvelope.create(
        source=planner_address("task-n1"), target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
        payload={"task_id": "task-n1", "status": "completed", "summary": SUMMARY, "run_no": 1}, correlation_id="c1",
        metadata={"origin_channel_id": "channel-lark"})
    asyncio.run(router._handle_planner_status(report))
    passed = [call.args[0] for call in router._bus.publish.await_args_list]

    async def main() -> list[tuple[Any, str]]:
        bus = MessageBus(runtime_root=tmp_path)
        manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        manager._bus = bus
        for envelope in passed:
            await manager._handle(envelope)
        queue = bus.get_queue("channel-lark")
        sent = [queue.get_nowait() for _ in range(queue.qsize())]
        await bus.shutdown()
        return [(envelope.message_type, envelope.payload.get("text", "")) for envelope in sent]

    return asyncio.run(main())


@pytest.mark.usefixtures("agent_db")
def test_a_research_task_does_not_tell_a_group_it_finished(tmp_path: Path) -> None:
    sent = _sent(tmp_path, group=True)
    assert MessageType.CHAT_NOTICE not in [kind for kind, _ in sent]
    assert all(SUMMARY not in text for _, text in sent)


@pytest.mark.usefixtures("agent_db")
def test_a_research_task_still_tells_a_direct_chat_it_finished(tmp_path: Path) -> None:
    sent = _sent(tmp_path, group=False)
    assert sent[-1][0] is MessageType.CHAT_NOTICE and SUMMARY in sent[-1][1]


@pytest.mark.usefixtures("agent_db")
def test_an_ordinary_task_still_tells_a_group_it_finished(tmp_path: Path) -> None:
    sent = _sent(tmp_path, group=True, research=False)
    assert sent[-1][0] is MessageType.CHAT_NOTICE and SUMMARY in sent[-1][1]
