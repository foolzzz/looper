"""/gates, /gate N <answer>, /gate N end and the reply "end" under a gate's card: answered by code in the Manager,
never reaching its model. The database and the gate service are stubbed (the real ones are checked in
``test_gate_channels_db``)."""

from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import chat_commands, chat_settings, gate_commands, gate_routing
from looper.agents.bus import MessageBus
from looper.agents.channels.base import DeliveryReceipt
from looper.agents.channels.chat_history import CHAT_RECORD, record_reply
from looper.agents.gate_routing import RouteKind
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.projects import RequestError
from looper.agents.ops.service import DEFAULT_SCOPE
from looper.db.tasks import TaskFilter
from looper.agents.tiers import manager as manager_module
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig

LARK = channel_address("lark", "channel-lark")
TELEGRAM = channel_address("telegram", "channel-telegram")


def _gate(task_id: str, label: str, name: str, *, topic: str = "选哪种存储？", chat_id: str = "",
          origin: str | None = None, hours: int = 3, options: list[str] | None = None,
          gate_id: int | None = None, state: str = "open") -> dict[str, Any]:
    return {"task_id": task_id, "step_key": label, "step_id": f"{task_id}-{label}", "topic": topic,
            "task_title": name, "task_goal_id": None, "task_requirement": "r", "origin_channel_id": origin,
            "chat_id": chat_id, "chat_kind": "chat", "chat_mention": None, "schedule_id": None,
            "state": state, **({"gate_id": gate_id} if gate_id is not None else {}),
            "opened_at": datetime.now(timezone.utc) - timedelta(hours=hours),
            "agenda": [{"id": "q1", "question": "用哪个库？", "options": options or [], "status": "open"},
                       {"id": "q2", "question": "done", "options": [], "status": "closed"}]}


class _World:
    """The gates that wait, what was posted to them, and what reached the model."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.gates: list[dict[str, Any]] = []
        self.listed_with: list[Any] = []
        self.posts: list[dict[str, Any]] = []
        self.refuse: RequestError | None = None
        self.delivered = "queued"
        self.sent_ok = True
        self.model: list[str] = []
        self.stored: list[str] = []

        async def open_gates(limit: int, *, chat: Any = None, dashboard: bool = False,
                              manager_id: Any = None, project_ids: Any = None, pool: Any = None) -> Any:
            self.listed_with.append(chat)
            if chat is None:
                return list(self.gates)[:limit]
            return [g for g in self.gates if g["chat_id"] == chat[1]][:limit]

        async def no_dashboard() -> None:
            return None

        async def post_message(task_id: str, label: str, data: Any, **kwargs: Any) -> dict[str, Any]:
            if self.refuse is not None:
                raise self.refuse
            self.posts.append({"task_id": task_id, "label": label, "data": dict(data), **kwargs})
            return {"delivered": self.delivered}

        async def task_name(task_id: str) -> str:
            return "登录重构"

        async def invoke(manager: Any, token: Any, prepared: Any) -> str:
            self.model.append(prepared.message)
            return "model answer"

        async def persist(manager: Any, envelope: Any, role: str, content: str, message_id: str) -> None:
            self.stored.append(content)

        async def get_by_gate_id(gate_id: int, *, pool: Any = None) -> dict[str, Any] | None:
            return next((g for g in self.gates if g.get("gate_id") == gate_id), None)

        monkeypatch.setattr(gate_commands.db_user_gates, "open_gates", open_gates)
        monkeypatch.setattr(gate_commands.db_user_gates, "get_by_gate_id", get_by_gate_id)
        monkeypatch.setattr(gate_routing.db_user_gates, "get_by_gate_id", get_by_gate_id)
        async def get_task(task_id: str) -> dict[str, Any]:
            return {"id": task_id, "manager_id": "manager"}

        monkeypatch.setattr(gate_commands.db_tasks, "get_task", get_task)
        monkeypatch.setattr(gate_commands, "dashboard_target", no_dashboard)
        monkeypatch.setattr(gate_commands, "post_message", post_message)
        monkeypatch.setattr(gate_routing, "post_message", post_message)
        monkeypatch.setattr(gate_routing, "task_name", task_name)
        monkeypatch.setattr(ManagerAgent, "_run_prepared", invoke)
        monkeypatch.setattr(ManagerAgent, "_persist_chat", persist)
        gate_commands._snapshots.clear()

    def send(self, text: str, *, source: Any = LARK, **context: Any) -> list[tuple[str, bool]]:
        """One message to a Manager; the texts it published back, with whether the channel is to store each."""
        sent: list[tuple[str, bool]] = []

        async def run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bus = MessageBus(runtime_root=root)
                manager = ManagerAgent(config=ManagerConfig(claude_bin="claude", work_dir=root), runtime_root=root)
                manager._bus = bus

                async def tools_problem() -> None:
                    return None

                async def current_scope() -> Any:
                    return DEFAULT_SCOPE

                async def library_with_server(library: Any, root: Any, **_: Any) -> Any:
                    return library

                manager.ops = SimpleNamespace(platform=SimpleNamespace(task_router=SimpleNamespace(
                    has_planner=lambda task_id: True)), tools_problem=tools_problem,
                    asks_in=lambda message_id: False, begin_turn=lambda turn, binding=None, **_: "", publish_binding=lambda binding, **_: None, end_turn=lambda turn: None,
                    library_with_server=library_with_server, current_scope=current_scope,
                    current_listing=AsyncMock(return_value=[]))
                base = {"chat_id": "42" if source == TELEGRAM else "ou_me", "chat_type": "p2p",
                        "sender_id": "ou_me", "message_id": "om_9"}
                await manager._handle(MessageEnvelope.create(
                    source=source, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
                    payload={"text": text, "channel_context": {**base, **context}}, correlation_id="c-1"))
                queue = bus.get_queue(source.agent_id)
                while not queue.empty():
                    envelope = queue.get_nowait()
                    if envelope.message_type is MessageType.AGENT_REPLY:
                        sent.append((envelope.payload.get("text"), CHAT_RECORD in envelope.metadata))
                        # What the channel's outbound loop does once it has tried to send the answer.
                        await record_reply("lark", envelope, DeliveryReceipt(channel="lark", success=self.sent_ok))
                await bus.shutdown()

        asyncio.run(run())
        return sent


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


@pytest.mark.usefixtures("agent_db")
class TestList:
    def test_a_private_chat_lists_every_gate_in_every_chat(self, world: _World) -> None:
        world.gates = [_gate("t1", "g1", "登录重构", chat_id="ou_me", options=["Redis", "DB"]),
                       _gate("t2", "g2", "报表", chat_id="oc_team", hours=1), _gate("t3", "g1", "网页任务")]
        [(text, stored)] = world.send("/gates")
        assert world.listed_with == [None]
        assert "1. 【登录重构】g1 选哪种存储？" in text and "2. 【报表】g2" in text and "3. 【网页任务】g1" in text
        assert "用哪个库？（选项：Redis / DB）" in text and "done" not in text
        assert "3 小时" in text and "/gate N" in text and "end" in text
        assert not stored and world.model == [] and world.stored == []

    def test_a_group_lists_only_its_own_gates(self, world: _World) -> None:
        world.gates = [_gate("t1", "g1", "登录重构", chat_id="ou_me"),
                       _gate("t2", "g2", "报表", chat_id="oc_team", origin="channel-lark")]
        [(text, _)] = world.send("/gates", chat_id="oc_team", chat_type="group")
        assert world.listed_with == [("channel-lark", "oc_team")]
        assert "报表" in text and "登录重构" not in text and world.model == []

    def test_nothing_waiting(self, world: _World) -> None:
        assert world.send("/gates") == [(gate_commands.NONE_WAITING, False)]

    def test_a_long_list_is_paged_and_the_numbers_go_on(self, world: _World) -> None:
        world.gates = [_gate(f"t{n}", "g1", f"任务{n}") for n in range(1, 23)]
        [(first, _)] = world.send("/gates")
        assert "20. 【任务20】" in first and "21." not in first and "/gates 2" in first
        [(second, _)] = world.send("/gates 2")
        assert "21. 【任务21】" in second and "22. 【任务22】" in second and "\n1. 【" not in second
        assert "/gates 3" not in second
        world.send("/gate 22 好")
        assert world.posts[0]["task_id"] == "t22"
        [(text, _)] = world.send("/gates 9")
        assert "没有第 9 页" in text

    def test_telegram_form_with_the_bot_name(self, world: _World) -> None:
        world.gates = [_gate("t1", "g1", "A")]
        [(text, _)] = world.send("/gates@loop_bot", source=TELEGRAM, chat_id="42", sender_id="42")
        assert "1. 【A】g1" in text


@pytest.mark.usefixtures("agent_db")
class TestAnswer:
    def _listed(self, world: _World) -> None:
        world.gates = [_gate("t1", "g1", "登录重构"), _gate("t2", "g2", "报表")]
        world.send("/gates")

    def test_an_answer_goes_to_the_gate_the_number_stood_for(self, world: _World) -> None:
        self._listed(world)
        [(text, stored)] = world.send("/gate 2 用 Redis")
        post = world.posts[0]
        assert (post["task_id"], post["label"], post["data"], post["end"]) == ("t2", "g2", {"text": "用 Redis"}, False)
        assert post["via"] == "command:lark" and post["origin"]["channel"] == "lark"
        assert post["origin"]["external_id"] == "om_9"
        assert text == "已交给 报表 的 g2" and not stored and world.model == []

    def test_the_operators_answer_is_marked_as_theirs_and_no_one_elses(self, world: _World,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
        """Whether the operator wrote it (the untrusted fence): their own Lark chat, the dashboard without a client."""
        from looper.agents import operator_identity

        async def operator(channel_id: str) -> str:
            return "ou_me"

        monkeypatch.setattr(operator_identity, "operator_sender_id", operator)
        web = channel_address("web")
        for context, source, own in [({}, LARK, True), ({"sender_id": "ou_other", "chat_id": "ou_other"}, LARK, False),
                                     ({"session_id": "s-1"}, web, True),
                                     ({"session_id": "s-1", "client": {"id": "c-1", "name": "helper"}}, web, False)]:
            world.gates = [_gate("t1", "g1", "登录重构")]
            world.send("/gates", source=source, **context)
            world.send("/gate 1 好", source=source, **context)
            assert world.posts[-1]["from_operator"] is own, (source, context)

    def test_the_number_is_the_snapshot_not_the_live_order(self, world: _World) -> None:
        self._listed(world)
        world.gates.insert(0, _gate("t9", "g1", "新来的"))  # a newer gate; the snapshot is unchanged
        world.send("/gate 1 好")
        assert world.posts[0]["task_id"] == "t1"

    def test_end(self, world: _World) -> None:
        self._listed(world)
        [(text, _)] = world.send("/gate 1 end")
        assert world.posts[0]["end"] is True and world.posts[0]["data"] == {"text": ""}
        assert world.posts[0]["via"] == "command:lark"
        assert text == "已请规划者按现在的结论结束 登录重构 的 g1"

    def test_a_stopped_task_keeps_the_answer(self, world: _World) -> None:
        self._listed(world)
        world.delivered = "kept"
        [(text, _)] = world.send("/gate 1 好")
        assert text.startswith("任务已停止") and "登录重构 g1" in text and "已交给" not in text

    def test_ending_a_gate_of_a_stopped_task_is_kept_too(self, world: _World) -> None:
        self._listed(world)
        world.delivered = "kept"
        [(text, _)] = world.send("/gate 1 end")
        assert world.posts[0]["end"] is True
        assert text.startswith("任务已停止") and "登录重构 g1" in text and "已请规划者" not in text

    def test_without_a_list_the_user_is_sent_to_the_list(self, world: _World) -> None:
        world.gates = [_gate("t1", "g1", "登录重构")]
        [(text, _)] = world.send("/gate 1 好")
        assert world.posts == [] and "/gates" in text and "1. 【登录重构】" in text

    def test_an_unknown_number_gets_the_fresh_list(self, world: _World) -> None:
        self._listed(world)
        [(text, _)] = world.send("/gate 7 好")
        assert world.posts == [] and "没有第 7 个" in text and "2. 【报表】" in text

    def test_a_stale_snapshot_is_not_used(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        self._listed(world)
        key = next(iter(gate_commands._snapshots))
        when, entries = gate_commands._snapshots[key]
        gate_commands._snapshots[key] = (when - gate_commands.SNAPSHOT_TTL_SEC - 1, entries)
        [(text, _)] = world.send("/gate 1 好")
        assert world.posts == [] and "/gates" in text

    def test_each_chat_has_its_own_numbers(self, world: _World) -> None:
        self._listed(world)
        [(text, _)] = world.send("/gate 1 好", chat_id="ou_other", sender_id="ou_other")
        assert world.posts == [] and "/gates" in text

    def test_a_gate_that_stopped_waiting_says_so(self, world: _World) -> None:
        self._listed(world)
        world.refuse = RequestError("409 Conflict", "gate g1 is closed: it does not wait for the user")
        [(text, _)] = world.send("/gate 1 好")
        assert "已经不在等你了" in text and world.model == []

    def test_a_list_that_was_not_delivered_numbers_nothing(self, world: _World) -> None:
        self._listed(world)
        world.gates = [_gate("t3", "g1", "新的任务"), _gate("t2", "g2", "报表")]
        world.sent_ok = False
        world.send("/gates")
        world.sent_ok = True
        [(text, _)] = world.send("/gate 1 end")
        assert world.posts == [] and "/gates" in text

    def test_a_list_is_the_snapshot_only_once_it_is_delivered(self, world: _World) -> None:
        world.gates = [_gate("t1", "g1", "登录重构")]
        envelope = MessageEnvelope.create(
            source=LARK, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
            payload={"text": "/gates", "channel_context": {"chat_id": "ou_me", "sender_id": "ou_me"}})

        async def listed() -> None:
            await gate_commands.handle(envelope, "/gates", has_planner=None, bus=None, source=MANAGER_ADDRESS)

        asyncio.run(listed())
        assert gate_commands._snapshots == {}
        gate_commands.settle(envelope.message_id, True)
        assert len(gate_commands._snapshots) == 1

    def test_a_missing_answer_gets_the_usage(self, world: _World) -> None:
        self._listed(world)
        assert world.send("/gate 1") == [(gate_commands.USAGE, False)]
        assert world.posts == []

    def test_other_text_reaches_the_model(self, world: _World) -> None:
        world.send("/gatesx hello")
        world.send("gate 1 hello")
        assert world.model == ["/gatesx hello", "gate 1 hello"]


@pytest.mark.usefixtures("agent_db")
class TestPrivateShorthandAndStableIds:
    @staticmethod
    def _set_operator(monkeypatch: pytest.MonkeyPatch, operator_id: str | None) -> None:
        from looper.agents import operator_identity

        async def operator(channel_id: str) -> str | None:
            return operator_id

        monkeypatch.setattr(operator_identity, "operator_sender_id", operator)

    def test_single_originating_gate_accepts_bare_gate_command_and_end(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._set_operator(monkeypatch, "ou_me")
        world.gates = [
            _gate("t1", "g1", "登录重构", chat_id="ou_me", origin="channel-lark", gate_id=12),
            _gate("t2", "g2", "群任务", chat_id="oc_team", origin="channel-lark", gate_id=13),
        ]
        # No /gates was ever run: /gate <answer> and /gate end target the 1 gate originating in this private chat.
        [(text, stored)] = world.send("/gate 用 Redis")
        assert text == "已交给 登录重构 的 g1" and not stored and world.model == []
        assert (world.posts[-1]["task_id"], world.posts[-1]["label"], world.posts[-1]["data"], world.posts[-1]["end"]) == (
            "t1", "g1", {"text": "用 Redis"}, False)

        [(end_text, _)] = world.send("/gate end")
        assert end_text == "已请规划者按现在的结论结束 登录重构 的 g1"
        assert world.posts[-1]["end"] is True and world.posts[-1]["data"] == {"text": ""}

    def test_bare_gate_command_refuses_ambiguity_other_chat_only_and_groups(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._set_operator(monkeypatch, "ou_me")
        # Only a gate from another chat exists: do not silently answer it; show the list.
        world.gates = [_gate("t2", "g2", "群任务", chat_id="oc_team", origin="channel-lark", gate_id=13)]
        [(text, _)] = world.send("/gate 用 Redis")
        assert world.posts == [] and "没有直接发起" in text and "[G-13]" in text

        # Two waiting gates originating in this private chat: do not guess; show the list.
        world.gates = [
            _gate("t1", "g1", "登录重构", chat_id="ou_me", origin="channel-lark", gate_id=12),
            _gate("t3", "g3", "缓存重构", chat_id="ou_me", origin="channel-lark", gate_id=14),
        ]
        [(ambiguous, _)] = world.send("/gate 用 Redis")
        assert world.posts == [] and "多条等待中" in ambiguous and "[G-12]" in ambiguous and "[G-14]" in ambiguous

        # Group chat never accepts /gate <answer> without an index or G-<id>.
        world.gates = [_gate("t2", "g2", "群任务", chat_id="oc_team", origin="channel-lark", gate_id=13)]
        [(group_reply, _)] = world.send("/gate 用 Redis", chat_id="oc_team", chat_type="group")
        assert world.posts == [] and group_reply == gate_commands.USAGE

    def test_gate_answer_starting_with_digits_disambiguates_against_list_snapshot(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._set_operator(monkeypatch, "ou_me")
        world.gates = [
            _gate("t1", "g1", "登录重构", chat_id="ou_me", origin="channel-lark", gate_id=12),
        ]
        # No /gates snapshot exists: leading digits are part of the answer to the single waiting gate.
        [(text, _)] = world.send("/gate 3 options are fine")
        assert text == "已交给 登录重构 的 g1"
        assert world.posts[-1]["data"] == {"text": "3 options are fine"}

        # Snapshot exists with only index 1: "3 options are fine" does not match snapshot index 3, so it still
        # answers the single waiting gate; index 1 matches the snapshot and strips "1".
        world.send("/gates")
        [(text2, _)] = world.send("/gate 3 options are fine")
        assert text2 == "已交给 登录重构 的 g1"
        assert world.posts[-1]["data"] == {"text": "3 options are fine"}

        [(text3, _)] = world.send("/gate 1 option A")
        assert text3 == "已交给 登录重构 的 g1"
        assert world.posts[-1]["data"] == {"text": "option A"}

    def test_short_id_routing_ignores_closed_gates(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._set_operator(monkeypatch, "ou_me")
        world.gates = [
            _gate("t1", "g1", "历史任务", chat_id="ou_me", origin="channel-lark", gate_id=7, state="passed"),
        ]
        world.send("G-7 summit notes")
        assert world.posts == []
        assert world.model == ["G-7 summit notes"]

    def test_stable_short_id_works_in_gate_command_and_direct_private_routing(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._set_operator(monkeypatch, "ou_me")
        world.gates = [
            _gate("t1", "g1", "登录重构", chat_id="ou_me", origin="channel-lark", gate_id=42),
            _gate("t2", "g2", "报表", chat_id="oc_team", origin="channel-lark", gate_id=43),
        ]
        # /gate G-<id> resolves directly without running /gates first.
        [(cmd_reply, _)] = world.send("/gate G-43 PostgreSQL")
        assert cmd_reply == "已交给 报表 的 g2" and world.model == []
        assert (world.posts[-1]["task_id"], world.posts[-1]["data"]) == ("t2", {"text": "PostgreSQL"})

        # Direct G-<id> <answer>, G-<id>: <answer>, and G-<id> end route without quote-reply.
        [(direct_reply, stored)] = world.send("G-42 Redis")
        assert direct_reply == "已交给 登录重构 的 g1" and not stored and world.model == []
        assert (world.posts[-1]["task_id"], world.posts[-1]["data"], world.posts[-1]["end"]) == (
            "t1", {"text": "Redis"}, False)

        [(colon_reply, _)] = world.send("G-42: 保留 90 天")
        assert colon_reply == "已交给 登录重构 的 g1" and world.model == []
        assert world.posts[-1]["data"] == {"text": "保留 90 天"}

        [(end_reply, _)] = world.send("G-42 end")
        assert end_reply == "已请规划者按现在的结论结束 登录重构 的 g1" and world.model == []
        assert world.posts[-1]["end"] is True and world.posts[-1]["data"] == {"text": ""}

    def test_unprefixed_private_text_is_never_hijacked_into_waiting_gate(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._set_operator(monkeypatch, "ou_me")
        world.gates = [_gate("t1", "g1", "登录重构", chat_id="ou_me", origin="channel-lark", gate_id=42)]
        for text in ("PostgreSQL", "帮我查一下今天的日志", "end", "G-42", "G-999999 summit notes"):
            world.send(text)
        assert world.posts == []
        assert world.model == ["PostgreSQL", "帮我查一下今天的日志", "end", "G-42", "G-999999 summit notes"]

    def test_private_operator_shortcuts_fail_closed_when_operator_unset_or_lookup_fails(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from looper.agents import operator_identity

        world.gates = [_gate("t1", "g1", "登录重构", chat_id="ou_me", origin="channel-lark", gate_id=42)]

        # 1. Unset operator_sender_id: direct G-<id> and bare /gate <answer> both fail closed.
        self._set_operator(monkeypatch, None)
        world.send("G-42 Redis")
        assert world.posts == [] and world.model == ["G-42 Redis"]
        [(unset_cmd, _)] = world.send("/gate Redis")
        assert world.posts == [] and unset_cmd == gate_commands.USAGE

        # 2. Exception reading operator_sender_id: also fails closed.
        async def boom(channel_id: str) -> str | None:
            raise RuntimeError("db unavailable")

        monkeypatch.setattr(operator_identity, "operator_sender_id", boom)
        world.send("G-42 Redis")
        assert world.posts == [] and world.model[-1] == "G-42 Redis"
        [(err_cmd, _)] = world.send("/gate Redis")
        assert world.posts == [] and err_cmd == gate_commands.USAGE

    def test_group_and_non_operator_cannot_use_private_shorthand_or_cross_chat_short_id(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._set_operator(monkeypatch, "ou_me")
        world.gates = [
            _gate("t1", "g1", "登录重构", chat_id="ou_me", origin="channel-lark", gate_id=42),
            _gate("t2", "g2", "同事任务", chat_id="ou_other", origin="channel-lark", gate_id=44),
        ]
        # Group chat ignores unquoted G-42 (reaches model, never posts to private gate).
        world.send("G-42 Redis", chat_id="oc_team", chat_type="group")
        assert world.posts == [] and world.model == ["G-42 Redis"]
        # Group chat /gate G-42 cannot reach a private gate.
        [(group_cmd, _)] = world.send("/gate G-42 Redis", chat_id="oc_team", chat_type="group")
        assert world.posts == [] and "没有 G-42" in group_cmd and "登录重构" not in group_cmd
        # Non-operator DM cannot use G-42, bare /gate <answer>, or cross-chat /gate G-42.
        world.send("G-42 Redis", chat_id="ou_other", sender_id="ou_other")
        assert world.posts == [] and world.model[-1] == "G-42 Redis"
        [(other_cmd, _)] = world.send("/gate Redis", chat_id="ou_other", sender_id="ou_other")
        assert world.posts == [] and other_cmd == gate_commands.USAGE
        [(other_cross, _)] = world.send("/gate G-42 Redis", chat_id="ou_other", sender_id="ou_other")
        assert world.posts == [] and "没有 G-42" in other_cross
        # Non-operator DM can still use /gate G-<id> for a gate originating in its own DM.
        [(other_own, _)] = world.send("/gate G-44 OK", chat_id="ou_other", sender_id="ou_other")
        assert other_own == "已交给 同事任务 的 g2" and world.posts[-1]["task_id"] == "t2"

    def test_scoped_manager_short_id_does_not_disclose_out_of_scope_task_title(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._set_operator(monkeypatch, "ou_me")
        gates = [
            {**_gate("ta", "g1", "公开项目A", chat_id="ou_me", origin="channel-lark", gate_id=51),
             "project_id": "proj-a", "task_manager_id": "manager"},
            {**_gate("tb", "g2", "机密项目B", chat_id="ou_me", origin="channel-lark", gate_id=52),
             "project_id": "proj-b", "task_manager_id": "manager"},
        ]
        world.gates = gates

        async def open_gates(limit: int, *, manager_id: Any = None, project_ids: Any = None, **kwargs: Any) -> Any:
            scope = TaskFilter(manager_id=manager_id, project_ids=project_ids)
            return [g for g in gates if scope.admits({"manager_id": g["task_manager_id"],
                                                     "project_id": g["project_id"]})][:limit]

        async def get_task(task_id: str) -> Any:
            return next({"id": g["task_id"], "manager_id": g["task_manager_id"],
                         "project_id": g["project_id"]} for g in gates if g["task_id"] == task_id)

        monkeypatch.setattr(gate_commands.db_user_gates, "open_gates", open_gates)
        monkeypatch.setattr(gate_commands.db_tasks, "get_task", get_task)
        envelope = MessageEnvelope.create(
            source=LARK, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
            payload={"channel_context": {"chat_id": "ou_me", "chat_type": "p2p", "sender_id": "ou_me"}})
        reply = asyncio.run(gate_commands.handle(
            envelope, "/gate G-52 yes", has_planner=lambda _: True, bus=None,
            source=MANAGER_ADDRESS, manager_id="manager-scoped", scope=TaskFilter(project_ids=("proj-a",))))
        assert reply is not None and "没有 G-52" in reply
        assert "机密项目B" not in reply and "g2" not in reply and world.posts == []


@pytest.mark.usefixtures("agent_db")
class TestHelp:
    """/help is answered by Looper on every channel, from the shared list, never by the model."""

    @pytest.mark.parametrize("source", [LARK, TELEGRAM, channel_address("web", "channel-web")])
    def test_each_channel_gets_the_shared_list(self, world: _World, source: Any) -> None:
        [(text, _)] = world.send("/help", source=source)
        assert world.model == []
        for name, desc in chat_commands.available():
            assert f"/{name} — {desc}" in text
        assert "/stop" not in text  # off by default

    def test_stop_is_listed_only_while_it_is_on(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(chat_settings, "_stop_enabled", True)
        [(text, _)] = world.send("/help")
        assert "/stop — " in text and world.model == []

    def test_the_bots_suffix_is_accepted_and_other_text_reaches_the_model(self, world: _World) -> None:
        world.send("/help@loop_bot", source=TELEGRAM)
        assert world.model == []
        world.send("/helpme")
        assert world.model == ["/helpme"]


@pytest.mark.usefixtures("agent_db")
class TestReplyUnderACard:
    def _reply(self, world: _World, text: str, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
        async def find(channel: str, chat: str, ids: Any, *, channel_id: str) -> dict[str, Any]:
            return {"task_id": "t1", "step_key": "g1", "state": "open"}

        monkeypatch.setattr(gate_routing.db_user_gates, "find_reference", find)
        monkeypatch.setattr(gate_routing.GateState, "waiting", property(lambda self: True))
        return world.send(text, reply_to="om_1")

    def test_a_reply_gets_a_receipt(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        [(text, stored)] = self._reply(world, "PostgreSQL", monkeypatch)
        assert text == "已交给 登录重构 的 g1" and not stored and world.model == []
        assert world.posts[0]["end"] is False and world.posts[0]["via"] == "lark"

    @pytest.mark.parametrize("word", ["end", "/end", " End "])
    def test_the_reply_end_ends_the_gate(self, world: _World, monkeypatch: pytest.MonkeyPatch, word: str) -> None:
        [(text, _)] = self._reply(world, word, monkeypatch)
        assert world.posts[0]["end"] is True and world.posts[0]["data"] == {"text": ""}
        assert text == "已请规划者按现在的结论结束 登录重构 的 g1" and world.model == []

    def test_end_inside_a_sentence_is_a_message(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        self._reply(world, "end it with Redis", monkeypatch)
        assert world.posts[0]["end"] is False and world.posts[0]["data"] == {"text": "end it with Redis"}

    def test_a_closed_gate_reaches_the_model_with_a_note(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        async def refuse(*args: Any, **kwargs: Any) -> Any:
            raise RequestError("409 Conflict", "gate g1 is closed")

        async def find(channel: str, chat: str, ids: Any, *, channel_id: str) -> dict[str, Any]:
            return {"task_id": "t1", "step_key": "g1", "state": "open"}

        monkeypatch.setattr(gate_routing.db_user_gates, "find_reference", find)
        monkeypatch.setattr(gate_routing.GateState, "waiting", property(lambda self: True))
        monkeypatch.setattr(gate_routing, "post_message", refuse)
        world.send("late", reply_to="om_1")
        assert world.model == ["late"]
        assert gate_routing._closed("t1", "g1", "x").kind is RouteKind.CLOSED

    def test_end_under_a_closed_card_is_answered_by_code(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        async def find(channel: str, chat: str, ids: Any, *, channel_id: str) -> dict[str, Any]:
            return {"task_id": "t1", "step_key": "g1", "state": "passed"}

        monkeypatch.setattr(gate_routing.db_user_gates, "find_reference", find)
        [(text, stored)] = world.send("end", reply_to="om_1")
        assert text == gate_routing.ENDED_REPLY and not stored and world.model == [] and world.posts == []

    def test_end_that_meets_a_409_is_answered_by_code(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        world.refuse = RequestError("409 Conflict", "gate g1 is closed")
        [(text, _)] = self._reply(world, "/end", monkeypatch)
        assert text == gate_routing.ENDED_REPLY and world.model == []


@pytest.mark.parametrize("answer_scope", [("proj-a",), ()])
def test_project_scope_gate_answer_rechecks_the_task_project(world: _World,
                                                            monkeypatch: pytest.MonkeyPatch,
                                                            answer_scope: tuple[str, ...]) -> None:
    async def run() -> None:
        gates = [{**_gate("ta", "g1", "A"), "project_id": "proj-a", "task_manager_id": "manager"},
                 {**_gate("tb", "g2", "B"), "project_id": "proj-b", "task_manager_id": "manager"}]

        async def open_gates(limit: int, *, manager_id: Any = None, project_ids: Any = None, **kwargs: Any) -> Any:
            scope = TaskFilter(manager_id=manager_id, project_ids=project_ids)
            return [g for g in gates if scope.admits({"manager_id": g["task_manager_id"],
                                                     "project_id": g["project_id"]})][:limit]

        async def get_task(task_id: str) -> Any:
            return next({"id": g["task_id"], "manager_id": g["task_manager_id"],
                         "project_id": g["project_id"]} for g in gates if g["task_id"] == task_id)

        async def get_by_gate_id(gate_id: int, *, pool: Any = None) -> dict[str, Any] | None:
            return next((g for g in self.gates if g.get("gate_id") == gate_id), None)

        monkeypatch.setattr(gate_commands.db_user_gates, "open_gates", open_gates)
        monkeypatch.setattr(gate_commands.db_user_gates, "get_by_gate_id", get_by_gate_id)
        monkeypatch.setattr(gate_routing.db_user_gates, "get_by_gate_id", get_by_gate_id)
        monkeypatch.setattr(gate_commands.db_tasks, "get_task", get_task)
        envelope = MessageEnvelope.create(source=LARK, target=MANAGER_ADDRESS,
            message_type=MessageType.USER_MESSAGE,
            payload={"channel_context": {"chat_id": "ou_me", "sender_id": "ou_me"}})

        async def call(text: str, ids: tuple[str, ...]) -> Any:
            return await gate_commands.handle(envelope, text, has_planner=lambda task_id: True,
                bus=None, source=MANAGER_ADDRESS, manager_id="manager-review", scope=TaskFilter(project_ids=ids))

        listed = await call("/gates", ("proj-a",))
        assert "【A】" in listed and "【B】" not in listed
        gate_commands.settle(envelope.message_id, True)
        await call("/gate 1 yes", ("proj-a",))
        assert [p["task_id"] for p in world.posts] == ["ta"]
        world.posts.clear()

        # The saved number referred to B when B was in scope; recheck against the current scope.
        await call("/gates", ("proj-b",))
        gate_commands.settle(envelope.message_id, True)
        reply = await call("/gate 1 yes", answer_scope)
        assert "不在这个管家的范围里" in reply and not world.posts
        assert "【B】" not in reply.split("\n\n", 1)[-1]

    asyncio.run(run())
