"""One status message per message answered in Lark and Telegram, edited in place: the status line itself, then
each channel end to end (Lark through the stand-in lark-cli, Telegram through a stand-in bot); and the reaction
each channel adds to a message it hands to the Manager. Nothing reaches a real chat or user."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lark_cli_stand_in import OPEN_ID, OTHER
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.status_line import MAX_PROGRESS_EDITS, StatusKind, StatusLines, phase_label, status_kind
from looper.agents.bus import MessageBus
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address

TOOLS = ["Bash", "Read", "Edit", "Grep", "WebFetch"]


def _phase(n: int) -> dict[str, Any]:
    if n % 3 == 0:
        return {"text": "thinking", "delta": False, "phase": True, "activity": "thinking"}
    tool = TOOLS[n % len(TOOLS)]
    return {"text": f"正在使用工具: {tool}", "delta": False, "phase": True, "activity": "tool", "tool": tool}


class _Chat:
    """A chat that records what the status line sends and edits."""

    def __init__(self, *, fail_send: bool = False, fail_edit: bool = False) -> None:
        self.sent: list[str] = []
        self.edits: list[str] = []
        self.fail_send = fail_send
        self.fail_edit = fail_edit

    async def send(self, chat: str, text: str) -> str | None:
        if self.fail_send:
            raise RuntimeError("Bot/User can NOT be out of the chat")
        self.sent.append(text)
        return f"om_{len(self.sent)}"

    async def edit(self, chat: str, message_id: str, text: str) -> None:
        if self.fail_edit:
            raise RuntimeError("the message was recalled")
        self.edits.append(text)


def _lines(chat: _Chat, **kwargs: Any) -> StatusLines:
    return StatusLines(channel="channel-test", send=chat.send, edit=chat.edit, **kwargs)


@pytest.mark.parametrize(("payload", "label"), [
    ({"phase": True, "activity": "thinking", "text": "thinking"}, ("思考中", False)),
    ({"phase": True, "activity": "tool", "tool": "Bash"}, ("运行命令 (Bash)", True)),
    ({"phase": True, "activity": "tool", "tool": "Read"}, ("读文件 (Read)", True)),
    ({"phase": True, "activity": "tool", "tool": "MultiEdit"}, ("改文件 (MultiEdit)", True)),
    ({"phase": True, "activity": "tool", "tool": "mcp__argos__query"}, ("调用工具 (mcp__argos__query)", True)),
    ({"phase": True, "activity": "tool", "tool": "Whatever"}, ("使用工具 (Whatever)", True)),
    ({"phase": True, "text": "整理结果"}, ("整理结果", False)),
    ({"text": "chunk", "delta": True}, None),
    ({"text": "not a phase"}, None),
])
def test_phase_labels(payload: dict[str, Any], label: tuple[str, bool] | None) -> None:
    assert phase_label(payload) == label


def test_a_burst_of_phases_is_one_message_then_the_closing_edit() -> None:
    chat = _Chat()

    async def main() -> None:
        lines = _lines(chat, interval=5.0)
        for n in range(10):
            await lines.update("c1", "oc_1", _phase(n))
        await lines.finish("c1")

    asyncio.run(main())
    assert len(chat.sent) == 1 and chat.sent[0].startswith("⏳ 处理中：思考中 · ")
    # All ten came within the edit interval: no progress edit, only the closing one.
    assert len(chat.edits) == 1 and chat.edits[0].startswith("✅ 完成 · 用时 0s · 工具 6 次")


def test_edits_are_throttled_and_show_the_latest_phase() -> None:
    chat = _Chat()

    async def main() -> None:
        lines = _lines(chat, interval=0.1)
        for n in range(1, 12):
            await lines.update("c1", "oc_1", _phase(n))
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.15)  # the trailing edit shows the last phase
        await lines.finish("c1")

    asyncio.run(main())
    progress = chat.edits[:-1]
    assert len(chat.sent) == 1
    assert 2 <= len(progress) <= 11 * 0.03 / 0.1 + 2  # about one per interval, never one per phase
    assert progress[-1].startswith("⏳ 处理中：读文件 (Read)")  # the last phase, shown by the trailing edit
    assert chat.edits[-1].startswith("✅ 完成")


def test_the_edit_cap_stops_progress_but_not_the_closing_edit() -> None:
    chat = _Chat()

    async def main() -> None:
        lines = _lines(chat, interval=0.01, max_edits=4)
        for n in range(1, 30):
            await lines.update("c1", "oc_1", _phase(n))
            await asyncio.sleep(0.015)
        await lines.finish("c1", error="claude exited with status 1\nTraceback ...")

    asyncio.run(main())
    assert len(chat.sent) == 1 and len(chat.edits) == 4 + 1
    assert chat.edits[-1] == "❌ 出错：claude exited with status 1 Traceback ..."
    assert MAX_PROGRESS_EDITS + 1 <= 20  # Feishu's limit per message


def test_long_turn_spreads_the_budget_and_leaves_an_explicit_running_status() -> None:
    chat = _Chat()
    now = 100.0
    edited_at: list[float] = []

    async def edit(*args: Any) -> None:
        edited_at.append(now - 100.0)
        await chat.edit(*args)

    async def main() -> None:
        nonlocal now
        lines = StatusLines(channel="test", send=chat.send, edit=edit, clock=lambda: now)
        await lines.update("c1", "oc_1", _phase(0))
        for second in range(1, 7201):
            now = 100.0 + second
            await lines.update("c1", "oc_1", _phase(second))
        assert len(chat.edits) == MAX_PROGRESS_EDITS
        assert 45 * 60 <= edited_at[-1] <= 60 * 60
        assert edited_at == [*range(3, 31, 3), 54, 98, 177, 319, 575, 1035, 1863, 3354]
        assert chat.edits[-2].startswith("⏳ 处理中：")
        assert chat.edits[-1] == f"⏳ 仍在处理（已用时 {int(edited_at[-1] // 60)} 分钟）"
        assert len(chat.sent) == 1
        await lines.finish("c1")

    asyncio.run(main())
    assert len(chat.edits) == MAX_PROGRESS_EDITS + 1 <= 20
    assert chat.edits[-1].startswith("✅ 完成 · 用时 7200s · 工具 ")


def test_short_turn_keeps_the_same_edit_times_and_phase_labels() -> None:
    chat = _Chat()
    now = 0.0
    edited_at: list[float] = []

    async def edit(*args: Any) -> None:
        edited_at.append(now)
        await chat.edit(*args)

    async def main() -> None:
        nonlocal now
        lines = StatusLines(channel="test", send=chat.send, edit=edit, clock=lambda: now)
        for second in range(29):
            now = float(second)
            await lines.update("c1", "oc_1", _phase(second))
        await lines.finish("c1")

    asyncio.run(main())
    assert edited_at == [*range(3, 28, 3), 28]
    assert chat.edits[:-1] == [f"⏳ 处理中：思考中 · {second}s" for second in range(3, 28, 3)]
    assert chat.edits[-1] == "✅ 完成 · 用时 28s · 工具 19 次"


def test_a_trailing_edit_uses_the_growing_gap_and_latest_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.channels import status_line

    chat = _Chat()
    now = 0.0
    waits: list[float] = []

    async def timeout(awaitable: Any, *, timeout: float) -> None:
        nonlocal now
        awaitable.close()
        waits.append(timeout)
        now += timeout
        raise asyncio.TimeoutError

    # Advance only this module's timer; no wall-clock wait or global asyncio patch.
    monkeypatch.setattr(status_line, "asyncio", SimpleNamespace(
        ensure_future=asyncio.ensure_future, wait_for=timeout, TimeoutError=asyncio.TimeoutError,
        gather=asyncio.gather))

    async def main() -> None:
        nonlocal now
        lines = _lines(chat, clock=lambda: now)
        for second in range(0, 31, 3):
            now = float(second)
            await lines.update("c1", "oc_1", _phase(second))
        now = 31.0
        await lines.update("c1", "oc_1", _phase(1))
        await lines.update("c1", "oc_1", _phase(2))
        await asyncio.sleep(0)  # one trailing edit, even without another phase
        assert waits == [23.0]
        assert chat.edits[-1] == "⏳ 处理中：改文件 (Edit) · 54s"
        await lines.finish("c1")

    asyncio.run(main())


def test_a_stopped_reply_closes_the_line_without_an_error_mark() -> None:
    chat = _Chat()

    async def main() -> None:
        lines = _lines(chat)
        await lines.update("c1", "oc_1", _phase(1))
        await lines.finish("c1", stopped=True)

    asyncio.run(main())
    assert chat.edits[-1] == "已停止" and "❌" not in chat.edits[-1]


def test_an_edit_failure_is_logged_once_and_never_becomes_more_messages(caplog: pytest.LogCaptureFixture) -> None:
    chat = _Chat(fail_edit=True)

    async def main() -> None:
        lines = _lines(chat, interval=0.01)
        for n in range(1, 8):
            await lines.update("c1", "oc_1", _phase(n))
            await asyncio.sleep(0.015)
        await lines.finish("c1")

    with caplog.at_level(logging.WARNING):
        asyncio.run(main())
    assert len(chat.sent) == 1 and chat.edits == []
    assert caplog.text.count("could not edit the status message") == 1


def test_a_status_message_that_could_not_be_sent_is_not_sent_again(caplog: pytest.LogCaptureFixture) -> None:
    chat = _Chat(fail_send=True)

    async def main() -> None:
        lines = _lines(chat, interval=0.01)
        for n in range(5):
            await lines.update("c1", "oc_1", _phase(n))
            await asyncio.sleep(0.015)
        await lines.finish("c1")

    with caplog.at_level(logging.WARNING):
        asyncio.run(main())
    assert (chat.sent, chat.edits) == ([], [])
    assert caplog.text.count("could not send the status message") == 1


def test_a_phase_after_the_answer_is_ignored_and_state_is_bounded() -> None:
    chat = _Chat()

    async def main() -> StatusLines:
        lines = _lines(chat)
        await lines.update("c1", "oc_1", _phase(0))
        await lines.finish("c1")
        await lines.update("c1", "oc_1", _phase(1))  # late: no new status message
        for n in range(250):
            await lines.update(f"c{n + 2}", "oc_1", _phase(0))
        return lines

    lines = asyncio.run(main())
    assert len(chat.sent) == 1 + 250
    assert lines.tracked() == 200


@pytest.mark.parametrize(("payload", "kind"), [
    ({"text": "thinking", "delta": False, "phase": True, "activity": "thinking"}, StatusKind.PHASE),
    ({"text": "任务已分解为 3 个步骤，开始执行..."}, StatusKind.PROGRESS),
    ({"text": "进度更新: 1/3 完成", "delta": False, "phase": False}, StatusKind.PROGRESS),
    ({"kind": "thinking_delta", "text": "Checking files"}, StatusKind.THINKING),
    ({"thinking_delta": "Inspecting stack trace"}, StatusKind.THINKING),
    ({"kind": "tool_start", "tool": "Read"}, StatusKind.TOOL_START),
    ({"tool_start": {"tool_use_id": "tu-1", "name": "Bash", "label": "Running tests"}}, StatusKind.TOOL_START),
    ({"text": "已并入当前回复", "phase": True, "merged_ack": True}, StatusKind.IGNORED),
    ({"text": "已并入当前回复", "phase": False, "merged_ack": True, "steer": "merged"}, StatusKind.IGNORED),
    ({"text": "tok", "delta": True}, StatusKind.IGNORED),
    ({"text": "tok", "delta": True, "phase": True}, StatusKind.IGNORED),
    ({"thinking_delta": ""}, StatusKind.IGNORED),
    ({"text": ""}, StatusKind.IGNORED),
    ({"text": "  \n"}, StatusKind.IGNORED),
    ({}, StatusKind.IGNORED),
])
def test_status_kinds(payload: dict[str, Any], kind: StatusKind) -> None:
    assert status_kind(payload) is kind


def test_phase_labels_for_tool_start_thinking_and_merged_ack() -> None:
    assert phase_label({"kind": "tool_start", "tool": "Read"}) == ("🔧 读文件 (Read)", True)
    assert phase_label({"tool_start": {"tool_use_id": "t1", "name": "looper_tasks", "label": "正在使用工具: looper_tasks"}}) == (
        "🔧 looper_tasks", True
    )
    assert phase_label({"tool_start": {"tool_use_id": "t2", "name": "looper_gates", "label": "Inspecting gates"}}) == (
        "🔧 Inspecting gates", True
    )
    assert phase_label({"kind": "thinking_delta", "text": "Check   logs\nnow"}) == ("思考中：Check logs now", False)
    assert phase_label({"thinking_delta": "x" * 60}) == (f"思考中：…{'x' * 35}", False)
    assert phase_label({"kind": "thinking_delta"}) == ("思考中", False)
    assert phase_label({"text": "已并入当前回复", "phase": False, "merged_ack": True}) is None


def test_merged_ack_never_opens_status_bubble() -> None:
    chat = _Chat()

    async def main() -> StatusLines:
        lines = _lines(chat)
        await lines.update("merged-1", "oc_1", {"text": "已并入当前回复", "phase": False, "merged_ack": True, "steer": "merged"})
        await lines.update("merged-2", "oc_1", {"text": "已并入当前回复", "phase": True, "merged_ack": True})
        return lines

    lines = asyncio.run(main())
    assert chat.sent == [] and chat.edits == []
    assert lines.tracked() == 0


def test_status_lines_min_edit_interval_and_unlimited_max_edits() -> None:
    chat = _Chat()
    now = 0.0

    async def main() -> None:
        nonlocal now
        lines = _lines(chat, clock=lambda: now, min_edit_interval=1.0, max_edits=None)
        await lines.update("tg-1", "1001", {"thinking_delta": "Starting analysis"})
        for second in range(1, 30):
            now = float(second)
            if second % 2 == 0:
                await lines.update("tg-1", "1001", {"tool_start": {"tool_use_id": f"tu-{second}", "name": "Read"}})
            else:
                await lines.update("tg-1", "1001", {"thinking_delta": f"Step {second} reasoning"})
        await lines.finish("tg-1")

    asyncio.run(main())
    assert len(chat.sent) == 1
    assert chat.sent[0].startswith("⏳ 处理中：思考中：Starting analysis")
    # 29 progress edits (exceeding Lark's 18-edit cap) + 1 closing edit, never capped to "仍在处理"
    assert len(chat.edits) == 30
    assert all("仍在处理" not in text for text in chat.edits)
    assert any("🔧 读文件 (Read)" in text for text in chat.edits)
    assert chat.edits[-1].startswith("✅ 完成 · 用时 29s · 工具 14 次")


# --- Lark, end to end through the stand-in lark-cli ---


@pytest.mark.parametrize("stop", [False, True])
def test_status_precedes_a_slow_quote_read_and_closes_even_when_withdrawn(
    tmp_path: Path, lark_cli_stand_in: Path, agent_db: Any, current_turn: Any,
    monkeypatch: pytest.MonkeyPatch, stop: bool,
) -> None:
    from looper.agents import chat_settings
    from looper.agents.channels import lark_quote
    from looper.agents.channels.lark import LarkChannelAdapter
    from looper.agents.tiers.manager import StopResult
    from tests.test_manager_stop import _manager, _Session

    monkeypatch.setattr(chat_settings, "_stop_enabled", True)

    async def main() -> None:
        session = _Session(hold=False)
        manager, bus, _ = _manager(tmp_path, session)
        adapter = LarkChannelAdapter(runtime_root=tmp_path,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
        adapter._correlation_chat["c1"] = "oc_dm"
        source = channel_address("lark")
        queue = bus.get_queue(source.agent_id)
        reading, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        before_read: list[MessageEnvelope] = []

        async def read(ref: Any, *, after: int) -> Any:
            while not queue.empty():
                before_read.append(queue.get_nowait())
            reading.set()
            try:
                await release.wait()
                return lark_quote.unread(ref, "recalled")
            finally:
                cancelled.set()

        manager.read_quote = read
        envelope = MessageEnvelope.create(source=source, target=MANAGER_ADDRESS,
            message_type=MessageType.USER_MESSAGE, correlation_id="c1",
            payload={"text": "summarize this", "channel_context": {"chat_id": "oc_dm", "chat_type": "p2p"},
                     "quote_ref": {"channel_id": "channel-lark", "chat_id": "oc_dm", "message_id": "om_in",
                                   "kind": "reply", "parent_id": "om_parent"}})
        handling = asyncio.create_task(manager._handle(envelope))
        try:
            await asyncio.wait_for(reading.wait(), 5)
            assert len(before_read) == 1 and before_read[0].payload.get("activity") == "thinking"
            assert (await adapter.deliver(before_read[0])).success
            assert adapter._status.tracked() == 1
            if stop:
                assert await manager.stop_turn(envelope.message_id, via="lark") is StopResult.STOPPING
            else:
                release.set()
            await asyncio.wait_for(handling, 5)
            while not queue.empty():
                assert (await adapter.deliver(queue.get_nowait())).success
            assert cancelled.is_set() and adapter._status.tracked() == 0
            assert len(session.turns) == (0 if stop else 1)
            edits = [call[-1] for call in _calls(lark_cli_stand_in) if "+messages-edit" in call]
            assert len(edits) == 1
            if stop:
                assert edits[0] == "已停止"
            else:
                # Single-bubble finalization replaces the status message in place with the final answer.
                assert edits[0] and not edits[0].startswith("⏳") and not edits[0].startswith("✅ 完成")
        finally:
            release.set()
            await asyncio.gather(handling, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(main())


def _envelope(kind: MessageType, payload: dict[str, Any], correlation_id: str = "c1") -> MessageEnvelope:
    return MessageEnvelope.create(source=MANAGER_ADDRESS, target=channel_address("lark"), message_type=kind,
                                  payload=payload, correlation_id=correlation_id)


def _calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_lark_sends_one_status_message_the_answer_then_closes_it(tmp_path: Path, lark_cli_stand_in: Path) -> None:
    from looper.agents.channels.lark import LarkChannelAdapter

    async def main() -> None:
        adapter = LarkChannelAdapter(profile="other", runtime_root=tmp_path,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
        adapter._correlation_chat["c1"] = "oc_dm"
        for n in range(10):
            await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(n)))
            await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, {"text": "tok", "delta": True}))
        assert (await adapter.deliver(_envelope(MessageType.AGENT_REPLY, {"text": "| a | b |\n|---|---|"}))).success
        # The Manager speaking on its own later: a message, no status.
        await adapter.deliver(_envelope(MessageType.AGENT_REPLY, {"text": "后来想到的", "autonomous": True}))

    asyncio.run(main())
    calls = _calls(lark_cli_stand_in)
    sends = [c for c in calls if "+messages-send" in c]
    edits = [c for c in calls if "+messages-edit" in c]
    # Single-bubble finalization: one status send edited in place to the final Markdown answer, plus the autonomous send.
    assert [c[c.index("--chat-id") + 2] for c in sends] == ["--text", "--markdown"]
    assert sends[0][-1].startswith("⏳ 处理中：思考中")
    assert sends[1][-1] == "后来想到的"
    assert edits[-1] == ["--profile", "other", "im", "+messages-edit", "--as", "bot", "--message-id", "om_0001",
                         "--markdown", "| a | b |\n|---|---|"]
    assert calls.index(edits[-1]) < calls.index(sends[1])


def test_lark_a_failed_turn_closes_the_status_with_the_reason(tmp_path: Path, lark_cli_stand_in: Path) -> None:
    from looper.agents.channels.lark import LarkChannelAdapter

    async def main() -> None:
        adapter = LarkChannelAdapter(runtime_root=tmp_path,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
        adapter._correlation_chat["c1"] = "oc_dm"
        await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(0)))
        await adapter.deliver(_envelope(MessageType.AGENT_REPLY, {
            "text": "Manager 出错，没能完成这次回复：claude exited 1", "error": "claude exited 1"}))

    asyncio.run(main())
    edits = [c for c in _calls(lark_cli_stand_in) if "+messages-edit" in c]
    assert [c[-1] for c in edits] == ["❌ 出错：claude exited 1"]


def test_lark_an_edit_failure_sends_nothing_more(tmp_path: Path, lark_cli_stand_in: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.channels.lark import LarkChannelAdapter

    # The status message's edits fail: the stand-in refuses edits of a message id ending in "gone".
    monkeypatch.setattr("looper.agents.channels.lark_cli.sent_message_id", lambda answer: "om_gone")

    async def main() -> None:
        adapter = LarkChannelAdapter(runtime_root=tmp_path,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
        adapter._status._interval = 0.01
        adapter._correlation_chat["c1"] = "oc_dm"
        for n in range(6):
            await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(n)))
            await asyncio.sleep(0.02)
        await adapter.deliver(_envelope(MessageType.AGENT_REPLY, {"text": "done"}))

    asyncio.run(main())
    calls = _calls(lark_cli_stand_in)
    assert len([c for c in calls if "+messages-send" in c]) == 2  # the status message and the answer
    assert len([c for c in calls if "+messages-edit" in c]) == 1  # the one that failed


def test_the_edit_command_dry_run_shape() -> None:
    from looper.agents.channels.lark_cli import edit_command

    assert edit_command("om_1", text="✅ 完成", profile="p") == [
        "lark-cli", "--profile", "p", "im", "+messages-edit", "--as", "bot", "--message-id", "om_1", "--text", "✅ 完成"]
    with pytest.raises(ValueError):
        edit_command("om_1")


# --- Telegram, with a stand-in bot ---


class _Bot:
    def __init__(self, *, fail_reaction: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_reaction = fail_reaction

    async def send_message(self, **kwargs: Any) -> Any:
        self.calls.append(("send", kwargs))
        return SimpleNamespace(message_id=100 + len(self.calls))

    async def edit_message_text(self, **kwargs: Any) -> Any:
        self.calls.append(("edit", kwargs))
        return SimpleNamespace(message_id=kwargs["message_id"])

    async def set_message_reaction(self, **kwargs: Any) -> bool:
        self.calls.append(("react", kwargs))
        if self.fail_reaction:
            raise RuntimeError("Bad Request: reactions are unavailable in this chat")
        return True


def test_telegram_has_the_same_status_line() -> None:
    pytest.importorskip("telegram")
    from looper.agents.channels.telegram import TelegramChannelAdapter

    bot = _Bot()

    async def main() -> None:
        adapter = TelegramChannelAdapter(bot_token="0:not-a-token",
                                         allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})))
        adapter._app = SimpleNamespace(bot=bot)
        adapter._correlation_chat["c1"] = 7
        for n in range(10):
            await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(n)))
        await adapter.deliver(_envelope(MessageType.AGENT_REPLY, {"text": "answer"}))
        await adapter.deliver(_envelope(MessageType.AGENT_REPLY, {"text": "on its own", "autonomous": True}))

    asyncio.run(main())
    kinds = [kind for kind, _ in bot.calls]
    assert kinds == ["send", "send", "edit", "send"]  # status, answer, closing edit, the autonomous reply
    status, answer, closing, own = (kwargs for _, kwargs in bot.calls)
    assert status["text"].startswith("⏳ 处理中：思考中") and "parse_mode" not in status
    assert answer["text"] == "answer"
    assert (closing["chat_id"], closing["message_id"]) == (7, 101) and closing["text"].startswith("✅ 完成")
    assert own["text"] == "on its own"


# --- The reaction to a message handed to the Manager ---


def _lark_dm(message_id: str, sender: str = OPEN_ID, **fields: Any) -> dict[str, Any]:
    return {"type": "im.message.receive_v1", "chat_id": "oc_dm", "chat_type": "p2p", "message_id": message_id,
            "message_type": "text", "sender_id": sender, "sender_type": "user", "content": "build it", **fields}


async def _settled(adapter: Any) -> None:
    for _ in range(500):
        if not adapter._reactions._pending:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("a reaction call did not finish")


def _reactions(log: Path) -> list[list[str]]:
    return [c for c in _calls(log) if c[c.index("im"):c.index("im") + 3] == ["im", "reactions", "create"]]


def _manager_texts(bus: MessageBus) -> list[str]:
    queue = bus.get_queue("manager")
    return [queue.get_nowait().payload["text"] for _ in range(queue.qsize())]


def test_lark_reacts_get_to_an_admitted_direct_message_without_holding_it(tmp_path: Path,
                                                                          lark_cli_stand_in: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.channels.lark import LarkChannelAdapter

    async def main() -> tuple[list[str], int]:
        started, release = asyncio.Event(), asyncio.Event()
        react = LarkChannelAdapter._react

        async def blocked_react(self: Any, chat_id: str, message_id: str) -> None:
            started.set()
            await release.wait()
            await react(self, chat_id, message_id)

        # Hold the reaction explicitly: journal I/O may otherwise outlast the CLI call.
        monkeypatch.setattr(LarkChannelAdapter, "_react", blocked_react)
        bus = MessageBus(runtime_root=tmp_path)
        adapter = LarkChannelAdapter(profile="other", runtime_root=tmp_path,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
        adapter._bus = bus
        try:
            await asyncio.wait_for(adapter._handle_lark_event(_lark_dm("om_9")), 5)
            await asyncio.wait_for(started.wait(), 5)
            # The Manager has the message while the reaction call is still running.
            texts, pending = _manager_texts(bus), len(adapter._reactions._pending)
        finally:
            release.set()
            await _settled(adapter)
            await bus.shutdown()
        return texts, pending

    texts, pending = asyncio.run(main())
    assert texts == ["build it"] and pending == 1
    assert _reactions(lark_cli_stand_in) == [["--profile", "other", "im", "reactions", "create", "--as", "bot",
                                              "--message-id", "om_9", "--data",
                                              '{"reaction_type": {"emoji_type": "Get"}}']]


def test_lark_a_rejected_sender_or_a_group_message_gets_no_reaction(tmp_path: Path,
                                                                    lark_cli_stand_in: Path) -> None:
    from looper.agents.channels.lark import LarkChannelAdapter

    async def main() -> list[str]:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = LarkChannelAdapter(runtime_root=tmp_path,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
        adapter._bus = bus
        await adapter._handle_lark_event(_lark_dm("om_1", sender=OTHER))
        await adapter._handle_lark_event(_lark_dm("om_2", chat_type="group"))
        await adapter._handle_lark_event(_lark_dm("om_3", message_type="sticker", content="[Sticker]"))
        await _settled(adapter)
        texts = _manager_texts(bus)
        await bus.shutdown()
        return texts

    assert asyncio.run(main()) == []
    assert _reactions(lark_cli_stand_in) == []


def test_lark_a_failed_reaction_is_logged_once_per_run_and_the_message_still_goes_on(
    tmp_path: Path, lark_cli_stand_in: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    from looper.agents.channels.lark import LarkChannelAdapter

    async def main() -> list[str]:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = LarkChannelAdapter(runtime_root=tmp_path,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
        adapter._bus = bus
        # The stand-in refuses a reaction to a message id ending in "noscope", naming the scope the app lacks.
        for n in (1, 2):
            await adapter._handle_lark_event(_lark_dm(f"om_{n}noscope"))
            await _settled(adapter)
        await adapter.stop()  # a new run of the channel logs its first failure again
        await adapter._handle_lark_event(_lark_dm("om_3noscope"))
        await _settled(adapter)
        texts = _manager_texts(bus)
        await bus.shutdown()
        return texts

    with caplog.at_level(logging.WARNING):
        texts = asyncio.run(main())
    assert texts == ["build it"] * 3
    assert len(_reactions(lark_cli_stand_in)) == 3  # one call per message, none retried
    lines = [r.getMessage() for r in caplog.records if "could not react" in r.getMessage()]
    assert len(lines) == 2
    assert lines[0].startswith("channel-lark: could not react to a message")
    assert "missing scope: im:message.reactions:write_only" in lines[0]
    assert not [c for c in _calls(lark_cli_stand_in) if "+messages-send" in c]  # never a chat message


def test_the_reaction_command_dry_run_shape() -> None:
    from looper.agents.channels.lark_cli import reaction_command

    assert reaction_command("om_1", profile="p") == [
        "lark-cli", "--profile", "p", "im", "reactions", "create", "--as", "bot", "--message-id", "om_1",
        "--data", '{"reaction_type": {"emoji_type": "Get"}}']


@pytest.mark.parametrize(("error", "reason"), [
    ({"message": "access denied", "missing_scopes": ["im:message.reactions:write_only"]},
     "access denied (missing scope: im:message.reactions:write_only)"),
    ({"message": "app has not applied for the required scope(s): im:message.reactions:write_only",
      "missing_scopes": ["im:message.reactions:write_only"]},
     "app has not applied for the required scope(s): im:message.reactions:write_only"),
    ({"message": "permission denied", "required_scope": "im:message"}, "permission denied (missing scope: im:message)"),
    ({"message": "not logged in"}, "not logged in"),
])
def test_a_failure_names_the_scope_lark_cli_reports_missing(error: dict[str, Any], reason: str) -> None:
    from looper.agents.channels.lark_cli import failure

    assert failure(json.dumps({"ok": False, "error": error})) == reason
    assert failure("panic: something broke") == "panic: something broke"


def _tg_message(user_id: int, chat_type: str = "private") -> Any:
    return SimpleNamespace(update_id=1, effective_user=SimpleNamespace(id=user_id, username="someone"),
                           effective_chat=SimpleNamespace(id=7, type=chat_type),
                           message=SimpleNamespace(message_id=55, text="build it"))


def test_telegram_reacts_with_eyes_to_an_admitted_direct_message(caplog: pytest.LogCaptureFixture,
                                                                 tmp_path: Path) -> None:
    pytest.importorskip("telegram")
    from looper.agents.channels.telegram import TelegramChannelAdapter

    async def main(bot: _Bot) -> list[str]:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = TelegramChannelAdapter(bot_token="0:not-a-token",
                                         allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})))
        adapter._app = SimpleNamespace(bot=bot)
        adapter._bus = bus
        await adapter._on_message(_tg_message(7), None)
        await adapter._on_message(_tg_message(8), None)  # not on the list
        await adapter._on_message(_tg_message(7, chat_type="group"), None)  # answered and acknowledged in groups too
        await adapter._cmd_status(_tg_message(7), None)
        await adapter._on_message(_tg_message(7), None)
        await _settled(adapter)
        texts = _manager_texts(bus)
        await bus.shutdown()
        return texts

    bot = _Bot()
    assert asyncio.run(main(bot)) == ["build it", "build it", "当前任务进度怎么样？", "build it"]
    assert bot.calls == [("react", {"chat_id": 7, "message_id": 55, "reaction": "👀"})] * 4

    failing = _Bot(fail_reaction=True)
    with caplog.at_level(logging.WARNING):
        assert len(asyncio.run(main(failing))) == 4
    assert len(failing.calls) == 4  # one call per message, none retried, nothing sent
    (line,) = [r.getMessage() for r in caplog.records if "could not react" in r.getMessage()]
    assert line.startswith("channel-telegram: could not react to a message") and "unavailable" in line


# --- The Manager's task progress: messages of their own, beside the status line ---


async def _manager_progress(tmp_path: Path, channel_id: str) -> list[MessageEnvelope]:
    """What the Manager sends the channel a task came from when the task is accepted and when its Planner reports."""
    from looper.agents.message import TASK_ROUTER_ADDRESS
    from looper.agents.tiers.manager import ManagerAgent, ManagerConfig

    bus = MessageBus(runtime_root=tmp_path)
    manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
    manager._bus = bus
    for kind, payload in ((MessageType.TASK_ACCEPTED, {"task_id": "t1", "step_count": 3}),
                          (MessageType.GOAL_STATUS, {"task_id": "t1", "status": "executing",
                                                     "summary": "进度更新: 1/3 完成"})):
        await manager._handle(MessageEnvelope.create(source=TASK_ROUTER_ADDRESS, target=MANAGER_ADDRESS,
                                                     message_type=kind, payload=payload, correlation_id="c1",
                                                     metadata={"origin_channel_id": channel_id}))
    queue = bus.get_queue(channel_id)
    progress = [queue.get_nowait() for _ in range(queue.qsize())]
    await bus.shutdown()
    return progress


async def _with_progress(tmp_path: Path, adapter: Any, channel_id: str) -> int:
    """Phases, the task's progress, a delta and empty statuses, then the answer; the status line's progress edits
    before the answer."""
    accepted, summary = await _manager_progress(tmp_path, channel_id)
    adapter._status._interval = 0  # every phase that changes the text edits at once
    adapter._correlation_chat["c1"] = adapter._correlation_chat.get("c1") or "oc_dm"
    await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(0)))
    assert (await adapter.deliver(accepted)).success
    await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(1)))
    for nothing in ({"text": "tok", "delta": True}, {"text": ""}, {"text": "  "}):
        assert (await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, nothing))).success
    assert (await adapter.deliver(summary)).success
    await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(2)))
    edits = adapter._status._open["c1"].edits
    await adapter.deliver(_envelope(MessageType.AGENT_REPLY, {"text": "done"}))
    return edits


def test_lark_sends_task_progress_as_messages_of_their_own(tmp_path: Path, lark_cli_stand_in: Path) -> None:
    from looper.agents.channels.lark import LarkChannelAdapter

    adapter = LarkChannelAdapter(runtime_root=tmp_path,
                                 allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
    edits = asyncio.run(_with_progress(tmp_path, adapter, "channel-lark"))
    calls = _calls(lark_cli_stand_in)
    sends = [c for c in calls if "+messages-send" in c]
    assert [(c[-2], c[-1]) for c in sends[1:]] == [("--markdown", "任务已分解为 3 个步骤，开始执行..."),
                                                   ("--markdown", "进度更新: 1/3 完成"), ("--markdown", "done")]
    assert sends[0][-2:] == ["--text", sends[0][-1]] and sends[0][-1].startswith("⏳ 处理中：思考中")
    # The phases edit the one status message; the progress counts as none of its edits.
    status_edits = [c for c in calls if "+messages-edit" in c]
    assert {c[c.index("--message-id") + 1] for c in status_edits} == {"om_0001"}
    assert edits == 2 and len(status_edits) == 3
    assert status_edits[-1][-1].startswith("✅ 完成") and status_edits[-1][-1].endswith("工具 2 次")


def test_telegram_sends_task_progress_as_messages_of_their_own(tmp_path: Path) -> None:
    pytest.importorskip("telegram")
    from looper.agents.channels.telegram import TelegramChannelAdapter

    bot = _Bot()
    adapter = TelegramChannelAdapter(bot_token="0:not-a-token",
                                     allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})))
    adapter._app = SimpleNamespace(bot=bot)
    adapter._correlation_chat["c1"] = 7
    edits = asyncio.run(_with_progress(tmp_path, adapter, "channel-telegram"))
    assert [kind for kind, _ in bot.calls] == ["send", "send", "edit", "send", "edit", "send", "edit"]
    texts = [kwargs["text"] for kind, kwargs in bot.calls if kind == "send"]
    assert texts[1:] == ["任务已分解为 3 个步骤，开始执行...", "进度更新: 1/3 完成", "done"]
    assert {kwargs["message_id"] for kind, kwargs in bot.calls if kind == "edit"} == {101}
    assert edits == 2


def test_telegram_stopped_turn_closes_status_line_as_stopped() -> None:
    pytest.importorskip("telegram")
    from looper.agents.channels.telegram import TelegramChannelAdapter

    bot = _Bot()

    async def main() -> None:
        adapter = TelegramChannelAdapter(
            bot_token="0:not-a-token",
            allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})),
        )
        adapter._app = SimpleNamespace(bot=bot)
        adapter._correlation_chat["c1"] = 7
        await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(0)))
        await adapter.deliver(_envelope(MessageType.AGENT_REPLY, {"text": "已停止。", "outcome": "stopped"}))

    asyncio.run(main())
    edits = [kwargs for kind, kwargs in bot.calls if kind == "edit"]
    assert len(edits) == 1
    assert edits[0]["text"] == "已停止"
    assert "✅" not in edits[0]["text"]


def test_channel_adapters_stop_cancels_status_line_trailing_tasks(tmp_path: Path) -> None:
    pytest.importorskip("telegram")
    from looper.agents.channels.lark import LarkChannelAdapter
    from looper.agents.channels.telegram import TelegramChannelAdapter
    from test_lark_transport import StubTransport

    async def main() -> None:
        # Lark adapter stop cancels pending status_line._trail tasks.
        lark_adapter = LarkChannelAdapter(
            runtime_root=tmp_path,
            transport=StubTransport(),
            allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})),
        )
        lark_adapter._correlation_chat["c1"] = "oc_dm"
        lark_adapter._status._interval = 30.0
        await lark_adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(0)))
        await lark_adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(1)))
        lark_trailing = lark_adapter._status._open["c1"].trailing
        assert lark_trailing is not None and not lark_trailing.done()
        await lark_adapter.stop()
        assert lark_trailing.done()
        assert lark_adapter._status.tracked() == 0

        # Telegram adapter stop cancels pending status_line._trail tasks.
        bot = _Bot()
        tg_adapter = TelegramChannelAdapter(
            bot_token="0:not-a-token",
            allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})),
        )
        tg_adapter._app = SimpleNamespace(bot=bot, updater=None, running=False, shutdown=lambda: asyncio.sleep(0))
        tg_adapter._correlation_chat["c2"] = 7
        tg_adapter._status._interval = 30.0
        await tg_adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(0), correlation_id="c2"))
        await tg_adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(1), correlation_id="c2"))
        tg_trailing = tg_adapter._status._open["c2"].trailing
        assert tg_trailing is not None and not tg_trailing.done()
        await tg_adapter.stop()
        assert tg_trailing.done()
        assert tg_adapter._status.tracked() == 0

    asyncio.run(main())


def test_status_line_replaceable_and_replace_respect_max_elapsed() -> None:
    chat = _Chat()
    now = 100.0

    async def main() -> None:
        nonlocal now
        lines = _lines(chat, clock=lambda: now)
        await lines.update("c1", "oc_1", _phase(0))
        assert lines.opened_at("c1") == 100.0
        assert lines.replaceable("c1", max_elapsed=15.0) is True
        now = 114.9
        assert lines.replaceable("c1", max_elapsed=15.0) is True
        now = 115.0
        assert lines.replaceable("c1", max_elapsed=15.0) is False
        called: list[str] = []

        async def _replace(message_id: str) -> None:
            called.append(message_id)

        assert await lines.replace("c1", _replace, max_elapsed=15.0) is False
        assert called == []
        # Status line remains open so finish() can still close it cleanly.
        await lines.finish("c1")
        assert chat.edits[-1] == "✅ 完成 · 用时 15s · 工具 0 次"
        assert lines.opened_at("c1") is None

    asyncio.run(main())


def test_lark_single_bubble_edit_failure_falls_back_to_new_message_and_finishes_status(tmp_path: Path) -> None:
    from looper.agents.channels.lark import LarkChannelAdapter
    from looper.agents.channels.lark_cli import LarkCliError
    from test_lark_transport import StubTransport

    class CrossTypeRefusalTransport(StubTransport):
        async def edit(self, message_id: str, *, text: str | None = None, markdown: str | None = None) -> None:
            self.calls.append(("edit", {"message_id": message_id, **({"text": text} if text is not None else {}),
                                        **({"markdown": markdown} if markdown is not None else {})}))
            if markdown is not None:
                raise LarkCliError("cannot change message type", code=230001)

        async def delete(self, message_id: str) -> None:
            self.calls.append(("delete", {"message_id": message_id}))

    async def main() -> None:
        transport = CrossTypeRefusalTransport()
        adapter = LarkChannelAdapter(runtime_root=tmp_path, transport=transport,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
        adapter._correlation_chat["c1"] = "oc_dm"
        await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(0)))
        receipt = await adapter.deliver(_envelope(MessageType.AGENT_REPLY, {"text": "final answer"}))
        assert receipt.success
        # Cross-type edit fails -> falls back to new message + finishes status in place, never recalls/deletes.
        assert [m for m, _ in transport.calls] == ["send", "edit", "send", "edit"]
        assert transport.calls[2][1]["markdown"] == "final answer"
        assert transport.calls[3][1]["text"].startswith("✅ 完成")
        assert adapter._status.tracked() == 0
        await adapter.stop()

    asyncio.run(main())


@pytest.mark.parametrize("outbound_enabled", [False, True])
def test_lark_card_only_reply_finishes_status_without_deleting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outbound_enabled: bool,
) -> None:
    from looper.agents import card_actions, chat_settings
    from looper.agents.channels.lark import LarkChannelAdapter
    from test_lark_transport import StubTransport

    monkeypatch.setattr(chat_settings, "_outbound_enabled", outbound_enabled)

    class CardDeleteTransport(StubTransport):
        async def send_card(self, card: dict[str, Any], *, chat_id: str | None = None,
                            user_id: str | None = None, idempotency_key: str | None = None) -> tuple[str | None, str | None]:
            self.calls.append(("send_card", {"chat_id": chat_id}))
            return "om_card_1", chat_id

        async def delete(self, message_id: str) -> None:
            self.calls.append(("delete", {"message_id": message_id}))

    async def main() -> None:
        transport = CardDeleteTransport()
        adapter = LarkChannelAdapter(runtime_root=tmp_path, transport=transport,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
        adapter._correlation_chat["c1"] = "oc_dm"
        await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(0)))
        card = card_actions.Card("Confirm action?", (card_actions.Button("Yes", "tok:yes", "primary"),))
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=channel_address("lark"),
            message_type=MessageType.AGENT_REPLY,
            correlation_id="c1",
            payload={"text": "Confirm action?"},
            metadata={"cards": [card.to_dict()]},
        )
        receipt = await adapter.deliver(env)
        assert receipt.success
        # Card reply sends the card and finishes the status bubble without recalling/deleting it.
        assert [m for m, _ in transport.calls] == ["send", "send_card", "edit"]
        assert transport.calls[2][1]["text"].startswith("✅ 完成")
        assert adapter._status.tracked() == 0
        await adapter.stop()

    asyncio.run(main())


def test_lark_status_replace_limited_to_short_turns_without_intervening_activity(tmp_path: Path) -> None:
    from looper.agents.channels.lark import LarkChannelAdapter
    from test_lark_transport import StubTransport

    class TrackingTransport(StubTransport):
        async def delete(self, message_id: str) -> None:
            self.calls.append(("delete", {"message_id": message_id}))

    async def main() -> None:
        now = 100.0
        transport = TrackingTransport()
        adapter = LarkChannelAdapter(runtime_root=tmp_path, transport=transport,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
        adapter._status._clock = lambda: now
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        try:
            # 1. Short turn (< 15s) with no intervening chat activity replaces the status bubble in place.
            adapter._correlation_chat["c_short"] = "oc_dm"
            await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(0), correlation_id="c_short"))
            now = 110.0
            receipt = await adapter.deliver(
                _envelope(MessageType.AGENT_REPLY, {"text": "quick answer"}, correlation_id="c_short")
            )
            assert receipt.success
            assert [m for m, _ in transport.calls] == ["send", "edit"]
            assert transport.calls[1][1]["markdown"] == "quick answer"

            # 2. Long turn (>= 15s) sends a new message and finishes the status bubble without deleting it.
            transport.calls.clear()
            now = 200.0
            adapter._correlation_chat["c_long"] = "oc_dm"
            await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(0), correlation_id="c_long"))
            now = 215.0
            receipt = await adapter.deliver(
                _envelope(MessageType.AGENT_REPLY, {"text": "long answer"}, correlation_id="c_long")
            )
            assert receipt.success
            assert [m for m, _ in transport.calls] == ["send", "send", "edit"]
            assert transport.calls[1][1]["markdown"] == "long answer"
            assert transport.calls[2][1]["text"].startswith("✅ 完成 · 用时 15s")

            # 3. Intervening message in the same chat during a short turn sends a new message and finishes status.
            transport.calls.clear()
            now = 300.0
            adapter._correlation_chat["c_intervening"] = "oc_dm"
            await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(0), correlation_id="c_intervening"))
            now = 302.0
            await adapter._handle_lark_event(_lark_dm("om_intervening", content="ping"))
            receipt = await adapter.deliver(
                _envelope(MessageType.AGENT_REPLY, {"text": "answer after ping"}, correlation_id="c_intervening")
            )
            assert receipt.success
            ops = [m for m, _ in transport.calls if m != "react"]
            assert ops == ["send", "send", "edit"]
            non_react = [args for m, args in transport.calls if m != "react"]
            assert non_react[1]["markdown"] == "answer after ping"
            assert non_react[2]["text"].startswith("✅ 完成 · 用时 2s")

            # 4. Oversized reply sends a new message and finishes status without calling delete.
            transport.calls.clear()
            now = 400.0
            adapter._correlation_chat["c_oversized"] = "oc_dm"
            await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, _phase(0), correlation_id="c_oversized"))
            now = 401.0
            big_text = "x" * 30_000
            receipt = await adapter.deliver(
                _envelope(MessageType.AGENT_REPLY, {"text": big_text}, correlation_id="c_oversized")
            )
            assert receipt.success
            assert [m for m, _ in transport.calls] == ["send", "send", "edit"]
            assert transport.calls[1][1]["markdown"] == big_text
            assert transport.calls[2][1]["text"].startswith("✅ 完成 · 用时 1s")
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_dismiss_retracts_status_message_and_falls_back_when_delete_fails(caplog: pytest.LogCaptureFixture) -> None:
    chat = _Chat()
    deleted: list[tuple[str, str]] = []

    async def delete_ok(chat_id: str, message_id: str) -> None:
        deleted.append((chat_id, message_id))

    async def delete_fail(chat_id: str, message_id: str) -> None:
        raise RuntimeError("recall window elapsed")

    async def main() -> None:
        lines = _lines(chat, interval=5.0)
        await lines.update("c_retract", "oc_1", _phase(0))
        await lines.dismiss("c_retract", delete_ok)
        # Subsequent updates on a dismissed correlation_id are ignored.
        await lines.update("c_retract", "oc_1", _phase(1))

        await lines.update("c_fallback", "oc_1", _phase(0))
        await lines.dismiss("c_fallback", delete_fail)

    with caplog.at_level(logging.WARNING):
        asyncio.run(main())

    assert deleted == [("oc_1", "om_1")]
    assert len(chat.sent) == 2
    assert len(chat.edits) == 1
    assert chat.edits[0].startswith("✅ 完成 · 用时 0s")
    assert "could not retract status message om_2" in caplog.text

