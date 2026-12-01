"""The Manager and user gates: a reply to a gate's message goes to the gate before the model (``gate_routing``),
a reply the gate kept or refused is answered by code and not kept in the chat's history (its answer names no record
for the channel to store), and a reply to a gate that no longer waits reaches the model with a note. The routing itself is checked on a real database in
``test_gate_channels_db``; here it is stubbed.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents.bus import MessageBus
from looper.agents.channels.chat_history import CHAT_RECORD
from looper.agents.gate_routing import EMPTY_REPLY, Route, RouteKind
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.tiers import manager as manager_module
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig

LARK = channel_address("lark", "channel-lark")


def _handle(monkeypatch: pytest.MonkeyPatch, routed: Route, text: str = "PostgreSQL",
            quote_ref: dict[str, str] | None = None) -> dict[str, Any]:
    """One Lark message (with ``quote_ref``, what the adapter says it replies to) to a Manager whose routing answers
    ``routed``: what it published (with whether the channel is to store it), what it stored, what reached its model
    and what it read of the quote."""
    seen: dict[str, Any] = {"model": [], "stored": [], "read": []}

    async def route(envelope: MessageEnvelope, **_: Any) -> Route:
        return routed

    async def invoke(self: Any, token: Any, prepared: Any) -> str:
        seen["model"].append((prepared.message, prepared.note))
        return "the Manager's answer"

    async def read_quote(ref: Any, *, after: int) -> Any:
        from looper.agents.channels import lark_quote

        seen["read"].append(ref.parent_id)
        return lark_quote.unread(ref, "recalled")

    async def persist(self: Any, envelope: MessageEnvelope, role: str, content: str, message_id: str) -> None:
        seen["stored"].append((role, content))

    monkeypatch.setattr(manager_module, "route_to_gate", route)
    monkeypatch.setattr(ManagerAgent, "_run_prepared", invoke)
    monkeypatch.setattr(ManagerAgent, "_persist_chat", persist)

    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus = MessageBus(runtime_root=root)
            manager = ManagerAgent(config=ManagerConfig(claude_bin="claude", work_dir=root), runtime_root=root)
            manager._bus = bus
            manager.read_quote = read_quote

            async def tools_problem() -> None:
                return None

            async def library_with_server(library: Any, root: Any, **_: Any) -> Any:
                return library

            manager.ops = SimpleNamespace(note_input=lambda turn, *sources: None, platform=SimpleNamespace(task_router=SimpleNamespace(
                has_planner=lambda task_id: True)), tools_problem=tools_problem,
                asks_in=lambda message_id: False, begin_turn=lambda turn, binding=None, **_: "", publish_binding=lambda binding, **_: None, end_turn=lambda turn: None,
                library_with_server=library_with_server, current_listing=AsyncMock(return_value=[]))
            await manager._handle(MessageEnvelope.create(
                source=LARK, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
                payload={"text": text, "channel_context": {"chat_id": "oc_dm", "chat_type": "p2p",
                                                           "message_id": "om_9", "reply_to": "om_1"},
                         **({"quote_ref": quote_ref} if quote_ref else {})},
                correlation_id="corr-1"))
            queue = bus.get_queue(LARK.agent_id)
            seen["sent"] = []
            while not queue.empty():
                envelope = queue.get_nowait()
                seen["sent"].append((envelope.message_type, envelope.payload.get("text"),
                                     CHAT_RECORD in envelope.metadata))
            await bus.shutdown()

    asyncio.run(run())
    return seen


@pytest.mark.usefixtures("agent_db")
class TestGateReplies:
    def test_an_empty_reply_refused_by_the_gate_is_answered_without_storing_it(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen = _handle(monkeypatch, Route(RouteKind.REFUSED, reply=EMPTY_REPLY), text="")
        assert seen["model"] == [] and seen["stored"] == []
        assert seen["sent"] == [(MessageType.AGENT_REPLY, EMPTY_REPLY, False)]

    def test_an_empty_message_to_no_gate_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = _handle(monkeypatch, Route(RouteKind.NONE), text="")
        assert seen["model"] == [] and seen["stored"] == [] and seen["sent"] == []

    def test_a_reply_the_gate_took_never_reaches_the_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = _handle(monkeypatch, Route(RouteKind.DELIVERED))
        assert seen["model"] == [] and seen["sent"] == [] and seen["stored"] == []

    @pytest.mark.parametrize("kind", [RouteKind.KEPT, RouteKind.REFUSED])
    def test_a_reply_the_gate_kept_or_refused_is_answered_by_code_and_not_stored(
        self, monkeypatch: pytest.MonkeyPatch, kind: RouteKind,
    ) -> None:
        seen = _handle(monkeypatch, Route(kind, reply="任务已停止，你的回答已保存，任务继续后交给规划者。"))
        assert seen["model"] == [] and seen["stored"] == []
        assert seen["sent"] == [(MessageType.AGENT_REPLY, "任务已停止，你的回答已保存，任务继续后交给规划者。", False)]

    def test_a_reply_to_a_closed_gate_reaches_the_model_with_a_note(self, monkeypatch: pytest.MonkeyPatch) -> None:
        note = "[Looper] This message replies to a message of gate g1 of task task-a, which no longer takes answers"
        seen = _handle(monkeypatch, Route(RouteKind.CLOSED, note=note))
        assert seen["model"] == [("PostgreSQL", note)]
        assert seen["stored"] == [("user", "PostgreSQL")]
        assert (MessageType.AGENT_REPLY, "the Manager's answer", True) in seen["sent"]

    @pytest.mark.parametrize("kind", [RouteKind.DELIVERED, RouteKind.KEPT, RouteKind.REFUSED, RouteKind.CLOSED,
                                      RouteKind.NONE])
    def test_a_gate_reply_that_quotes_its_post_is_routed_first_and_read_only_by_a_turn(
        self, monkeypatch: pytest.MonkeyPatch, kind: RouteKind,
    ) -> None:
        """A reply to a gate's post carries the post as what it quotes: the gate gets it before anything is read, and
        only a message that becomes a model turn reads the quote."""
        ref = {"channel_id": "channel-lark", "chat_id": "oc_dm", "message_id": "om_9", "kind": "reply",
               "parent_id": "om_1"}
        seen = _handle(monkeypatch, Route(kind, reply="已收到。" if kind in (RouteKind.KEPT, RouteKind.REFUSED) else ""),
                       quote_ref=ref)
        turn = kind in (RouteKind.CLOSED, RouteKind.NONE)
        assert seen["read"] == (["om_1"] if turn else [])
        assert [message for message, _ in seen["model"]] == (["PostgreSQL"] if turn else [])

    def test_any_other_message_is_the_managers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = _handle(monkeypatch, Route(RouteKind.NONE))
        assert seen["model"] == [("PostgreSQL", "")]
        assert (MessageType.AGENT_REPLY, "the Manager's answer", True) in seen["sent"]
