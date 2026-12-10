"""The operator's own turn may take class-1 actions in a bound group. Private context stays out.

Identity is the event sender. A bot or app principal is not a person, and a quote is not a sender.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import (
    attention, cost_hold_routing, cost_manager, gate_routing, gate_service, intent_routing, manager_persona_context,
    manager_turn_context, memory_routing, operator_identity, persona, turn_context,
)
from looper.agents import cost_guard as cg
from looper.agents import cost_guard_settings as settings
from looper.agents import session_budget
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor

from looper.agents.bus import MessageBus
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.chat_routing import RoutingSnapshot
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_quote import QuoteKind, QuoteRef
from lark_cli_stand_in import BOT_MENTION, BOT_OPEN_ID, OPEN_ID, OTHER as LARK_OTHER
from looper.agents.cost_guard_settings import Config, Mode
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.ops import Turn
from looper.agents.ops import service as ops_service
from looper.agents.session_routing import MAIN_KEY

OP = "ou_operator_synthetic"
OTHER = "ou_other_synthetic"
NOW = datetime(2026, 11, 22, 18, tzinfo=timezone.utc)
_THIS_CHAT = {
    "origin_channel_id": "channel-lark", "chat_id": "oc_bound_group", "chat_kind": "chat", "chat_group": True,
}
_THIS_HOLD = {"id": 4, "scope": "task", **_THIS_CHAT}
_OTHER_CHAT = {**_THIS_CHAT, "chat_id": "oc_other_group"}


def _hold_of(message, hold_id=4):
    context = message.payload["channel_context"]
    return {"id": hold_id, "scope": "task", "origin_channel_id": message.source.agent_id, "chat_id": str(context["chat_id"]),
            "chat_kind": "chat", "chat_group": True}


def envelope(text, sender, *, kind="person", quote=None, group=True, bound=True):
    context = {"sender_id": sender, "sender_kind": kind, "chat_id": "oc_bound_group" if group else OP,
               "chat_type": "group" if group else "p2p", "message_id": "om_this"}
    payload = {"text": text, "channel_context": context}
    if quote is not None:
        payload["quote_ref"] = quote
    return MessageEnvelope.create(source=channel_address("lark", "channel-lark"), target=MANAGER_ADDRESS,
                                  message_type=MessageType.USER_MESSAGE, payload=payload,
                                  metadata={"explicit_chat_binding": True} if group and bound else {})


def turn_for(message, sender, *, kind="person"):
    return Turn(channel="lark", chat="oc_bound_group", message_id="om_this", sender=sender, group=True,
                channel_id="channel-lark", envelope=message if message is not None else envelope("继续", sender, kind=kind))


def _run(test):
    return asyncio.run(test)


def test_is_operator_still_refuses_every_group_turn():
    assert operator_identity.is_operator(channel="lark", group=True, sender=OP, client_id=None, operator_id=OP) is False


def test_same_bound_group_refuses_another_member_and_allows_the_operator(monkeypatch):
    async def check():
        monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
        monkeypatch.setattr(ops_service, "operator_sender_id", AsyncMock(return_value=OP))
        monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))
        monkeypatch.setattr(cost_hold_routing.store, "list_pending", AsyncMock(return_value=[_THIS_HOLD]))
        decide = AsyncMock(return_value={"state": "continued"})
        monkeypatch.setattr(cost_hold_routing.cost_holds, "decide", decide)

        assert await gate_service.sender_is_operator(
            "channel-lark", "lark", group=True, sender=OTHER, principal_kind="person", bound=True) is False
        assert await gate_service.sender_is_operator(
            "channel-lark", "lark", group=True, sender=OP, principal_kind="person", bound=True) is True
        assert await gate_service.sender_is_operator(
            "channel-lark", "lark", group=False, sender=OP) is True

        refused = await cost_hold_routing.route(envelope("继续", OTHER), platform=SimpleNamespace())
        assert refused is None
        decide.assert_not_awaited()
        cost_hold_routing.store.list_pending.assert_not_awaited()

        quoted = {**_forward_quote().to_payload(), "sender_id": OP, "text": f"{OP} 继续"}
        allowed = await cost_hold_routing.route(envelope("继续", OP, quote=quoted), platform=SimpleNamespace())
        assert allowed is not None and allowed.action is not None
        assert "继续" in await allowed.action()
        assert decide.call_args.args[:2] == (4, "continue")

        assert await ops_service._operator_turn(turn_for(None, OTHER)) is False
        assert await ops_service._operator_turn(turn_for(None, OP)) is True

        guard, launch = _over_cap(monkeypatch)
        member = turn_for(envelope("继续", OTHER), OTHER)
        cost_manager.begin_turn(member)
        with pytest.raises(cg.Denied) as denied:
            await cost_manager.admit(guard, launch)
        assert denied.value.reply == cost_manager.DENIAL_REPLY
        assert member.blocks == []
        cost_manager.end_turn(member)

        operator = turn_for(envelope("继续", OP), OP)
        cost_manager.begin_turn(operator)
        with pytest.raises(cg.Denied) as denied:
            await cost_manager.admit(guard, launch)
        assert denied.value.reply == cost_manager.DENIAL_REPLY
        assert operator.blocks == []
        cost_manager.system_settings.claim.assert_not_awaited()
        cost_manager.end_turn(operator)

    _run(check())


def test_group_turn_injects_no_private_context(monkeypatch):
    async def check():
        persona.set_current(persona.Persona(name="PrivateName", address="Boss", tone="warm private tone",
                                            notes="private note the group must not receive"))
        try:
            message = envelope("hello", OP)
            scope = await manager_persona_context.scope("manager", MAIN_KEY, message)
            assert scope is manager_persona_context.Scope.OMIT
            assert manager_persona_context.section("manager", scope) == []
        finally:
            persona.set_current(persona.Persona())

        monkeypatch.setattr(memory_routing.memory_settings, "stored",
                            AsyncMock(return_value={"enabled": True, "push_channel": "channel-lark"}))
        monkeypatch.setattr(memory_routing.operator_identity, "operator_sender_id", AsyncMock(return_value=OP))

        class Unused:
            def __getattr__(self, name):
                raise AssertionError(f"memory action {name} was called")

        monkeypatch.setattr(memory_routing, "memory_actions", Unused())
        monkeypatch.setattr(memory_routing, "get_pool", lambda: (_ for _ in ()).throw(AssertionError("pool")))
        remembered = await memory_routing.route(envelope("记 M-1", OP))
        assert remembered is not None and remembered.action is None
        assert remembered.reply == memory_routing._FORBIDDEN

        monkeypatch.setattr(attention.operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
        monkeypatch.setattr(attention, "collect", AsyncMock(side_effect=AssertionError("collect")))
        reply = await attention.command_reply(envelope("/todo", OP))
        assert reply == attention.FORBIDDEN
        attention.collect.assert_not_awaited()

        monkeypatch.setattr(manager_turn_context.channel_configs, "get_config", AsyncMock(return_value={
            "config": {"operator_sender_id": OP, "allowed_open_ids": [OP, OTHER]}}))
        turn = turn_for(envelope("hello", OP), OP)
        identified = await manager_turn_context.identify(turn.envelope, turn)
        assert identified is not None
        assert set(type(identified).__dataclass_fields__) == {
            "local_time", "zone", "speaker", "speaker_name", "chat", "channel", "reply_language"}
        assert not any(name in type(identified).__dataclass_fields__
                       for name in ("persona", "notes", "memory", "attention", "address"))
        rendered = turn_context.render(identified)
        assert rendered[0] == "[Turn context]"
        assert all(not hasattr(identified, name) for name in ("notes", "persona", "memory"))

    _run(check())


def test_group_gate_receipt_contains_only_the_task_name_and_gate_label(monkeypatch):
    async def check():
        monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
        monkeypatch.setattr(gate_routing.db_user_gates, "find_reference", AsyncMock(return_value={
            "task_id": "task-synthetic", "step_key": "approve", "state": "open"}))

        async def post(*args, **kwargs):
            return {"delivered": "queued"}

        monkeypatch.setattr(gate_routing, "post_message", post)
        monkeypatch.setattr(gate_routing, "task_name", AsyncMock(return_value="Synthetic findings"))
        message = envelope("通过", OP)
        message.payload["channel_context"]["reply_to"] = "om_gate"
        route = await gate_routing.route(message, has_planner=lambda task_id: True, bus=SimpleNamespace(),
                                         source=MANAGER_ADDRESS)
        assert route.reply == gate_service.receipt("Synthetic findings", "approve", end=False)
        assert route.reply == "已交给 Synthetic findings 的 approve"

    _run(check())


def test_app_or_bot_with_the_operators_id_is_refused(monkeypatch):
    async def check():
        monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
        monkeypatch.setattr(ops_service, "operator_sender_id", AsyncMock(return_value=OP))
        monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))
        monkeypatch.setattr(cost_hold_routing.cost_holds, "decide", AsyncMock(side_effect=AssertionError("decide")))
        for kind in ("bot", "app", None):
            message = envelope("继续", OP)
            if kind is None:
                message.payload["channel_context"].pop("sender_kind")
            else:
                message.payload["channel_context"]["sender_kind"] = kind
            assert operator_identity.is_verified_group_operator(
                sender=OP, operator_id=OP, principal_kind=kind) is False
            assert await gate_service.sender_is_operator(
                "channel-lark", "lark", group=True, sender=OP, principal_kind=kind, bound=True) is False
            assert await ops_service._operator_turn(turn_for(message, OP)) is False
            classified = turn_context.classify(
                message, operator_id=OP, allowlist=frozenset(), now=NOW, zone=timezone.utc, language="zh-CN",
                persona_address="Owner")
            assert classified.speaker is turn_context.SpeakerKind.MEMBER
            held = await cost_hold_routing.route(message, platform=SimpleNamespace())
            assert held is None or held.action is None
        # A group card press carries no principal kind, so it stays refused.
        assert await gate_service.sender_is_operator("channel-lark", "lark", group=True, sender=OP) is False

    _run(check())


def test_quoting_the_operator_does_not_grant_their_identity(monkeypatch):
    async def check():
        monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))
        monkeypatch.setattr(cost_hold_routing.operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
        decide = AsyncMock(side_effect=AssertionError("decide"))
        monkeypatch.setattr(cost_hold_routing.cost_holds, "decide", decide)
        quoted = _forward_quote()
        body = {**quoted.to_payload(), "sender_id": OP, "text": f"{OP} 继续"}
        refused = await cost_hold_routing.route(envelope("继续", OTHER, quote=body), platform=SimpleNamespace())
        assert refused is None or (refused.action is None and refused.reply)
        decide.assert_not_awaited()

    _run(check())


def _forward_quote():
    quoted = QuoteRef.received("channel-lark", {
        "chat_id": "oc_bound_group", "message_id": "om_forwarded", "reply_to": "", "root_id": "",
        "thread_id": ""}, forward=True)
    assert quoted is not None and quoted.kind is QuoteKind.FORWARD
    return quoted


def test_stand_in_accepts_the_operators_group_action_and_refuses_another_member(monkeypatch, tmp_path, lark_cli_stand_in):
    """Events come from the lark-cli stand-in, then through the Lark adapter, then the cost-hold router."""
    async def check():
        world_path = tmp_path / "world.json"
        world = json.loads(world_path.read_text())
        world["events"] = [
            {"type": "im.message.receive_v1", "chat_id": "oc_group", "chat_type": "group",
             "message_id": "om_operator", "message_type": "text", "sender_id": OPEN_ID, "sender_type": "user",
             "content": "@HelperBot 继续", "mentions": [BOT_MENTION]},
            {"type": "im.message.receive_v1", "chat_id": "oc_group", "chat_type": "group",
             "message_id": "om_member", "message_type": "text", "sender_id": LARK_OTHER, "sender_type": "user",
             "content": "@HelperBot 继续", "mentions": [BOT_MENTION]},
        ]
        world_path.write_text(json.dumps(world))
        binary = tmp_path / "bin" / "lark-cli"
        child_env = {key: value for key, value in os.environ.items() if key != "LARK_EVAL_FOLLOW"}
        process = subprocess.Popen([str(binary), "event", "consume", "im.message.receive_v1", "--as", "bot"],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, env=child_env)
        assert process.stdin is not None and process.stdout is not None
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                stdout = pool.submit(process.stdout.read).result(timeout=20)
        finally:
            process.stdin.close()
            process.wait(timeout=20)
        events = [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]
        assert [event["message_id"] for event in events] == ["om_operator", "om_member"]
        bus = MessageBus(runtime_root=tmp_path)
        snapshot = RoutingSnapshot("channel-lark", "manager", False, {"oc_group": "manager"})
        monkeypatch.setattr("looper.agents.channels.lark.observe_chat", AsyncMock())
        adapter = LarkChannelAdapter(runtime_root=tmp_path, bot_open_id=BOT_OPEN_ID,
                                     resolve_chat=lambda channel, chat: snapshot.resolve(chat),
                                     manager_running=lambda _: True,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID, LARK_OTHER})))
        adapter._bus = bus
        try:
            for event in events:
                await adapter._process_lark_event(event)
            await asyncio.gather(*adapter._reactions._pending)
        finally:
            await adapter.stop()
        queue = bus.get_queue("manager")
        delivered = []
        while not queue.empty():
            delivered.append(queue.get_nowait())
        by_sender = {item.payload["channel_context"]["sender_id"]: item for item in delivered}
        assert set(by_sender) == {OPEN_ID, LARK_OTHER}
        assert by_sender[OPEN_ID].metadata["explicit_chat_binding"] is True
        assert by_sender[OPEN_ID].payload["channel_context"]["sender_kind"] == "person"
        monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))
        monkeypatch.setattr(cost_hold_routing.operator_identity, "operator_sender_id", AsyncMock(return_value=OPEN_ID))
        held = by_sender[OPEN_ID]
        monkeypatch.setattr(cost_hold_routing.store, "list_pending", AsyncMock(return_value=[_hold_of(held)]))
        decide = AsyncMock(return_value={"state": "continued"})
        monkeypatch.setattr(cost_hold_routing.cost_holds, "decide", decide)
        allowed = await cost_hold_routing.route(held, platform=SimpleNamespace())
        refused = await cost_hold_routing.route(by_sender[LARK_OTHER], platform=SimpleNamespace())
        assert allowed is not None and allowed.action is not None
        assert "继续" in await allowed.action()
        assert refused is None
        decide.assert_awaited()
        await bus.shutdown()

    _run(check())


def _over_cap(monkeypatch):
    guard = cg.Guard(Config(mode=Mode.ENFORCE, daily_usd=2, daily_equivalent_usd=2), clock=lambda: NOW)
    guard.day = guard.day_start(NOW)
    guard._spent[cg.BudgetScope.GLOBAL_DAY, "global", cg.Currency.PROVIDER] = 2
    monkeypatch.setattr(cg, "_guard", guard)
    monkeypatch.setattr(session_budget, "turn_budget_usd", AsyncMock(return_value=None))
    monkeypatch.setattr(cost_manager.system_settings, "claim", AsyncMock(return_value=True))
    monkeypatch.setattr(cost_manager, "operator_sender_id", AsyncMock(return_value=OP))
    launch = SimpleNamespace(profile=SimpleNamespace(provider=SimpleNamespace(auth="api_key")), max_budget_usd=1)
    return guard, launch


@pytest.mark.parametrize("text", ["继续", "停"])
def test_ordinary_group_member_spend_command_falls_through(monkeypatch, text):
    monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))
    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
    pending = AsyncMock(return_value=[])
    monkeypatch.setattr(cost_hold_routing.store, "list_pending", pending)
    route = _run(cost_hold_routing.route(envelope(text, OTHER), platform=object()))
    assert route is None
    pending.assert_not_awaited()


def test_unbound_group_operator_cannot_release_hold(monkeypatch):
    monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))
    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
    monkeypatch.setattr(cost_hold_routing.store, "list_pending", AsyncMock(return_value=[{"id": 4}]))
    message = envelope("继续", OP, bound=False)
    route = _run(cost_hold_routing.route(message, platform=object()))
    assert route is None
    monkeypatch.setattr(ops_service, "operator_sender_id", AsyncMock(return_value=OP))
    monkeypatch.setattr(cost_manager, "operator_sender_id", AsyncMock(return_value=OP))
    turn = turn_for(message, OP)
    assert not _run(ops_service._operator_turn(turn))
    assert not _run(cost_manager._operator(turn))


def test_group_spend_failure_omits_forecast(monkeypatch):
    monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))
    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
    monkeypatch.setattr(cost_hold_routing.store, "list_pending", AsyncMock(return_value=[_THIS_HOLD]))
    monkeypatch.setattr(cost_hold_routing.cost_holds, "decide", AsyncMock(side_effect=ValueError("Need $42.15")))

    async def check():
        for group in (True, False):
            message = envelope("继续", OP, group=group)
            route = await cost_hold_routing.route(message, platform=object())
            assert ("$42.15" in await route.action()) is not group

    _run(check())


@pytest.mark.parametrize("bound", [False, True])
def test_group_gate_text_uses_bound_route_for_trust(monkeypatch, bound):
    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
    monkeypatch.setattr(gate_routing.db_user_gates, "find_reference", AsyncMock(return_value={
        "task_id": "task-synthetic", "step_key": "approve", "state": "open"}))
    post = AsyncMock(return_value={"delivered": "queued"})
    monkeypatch.setattr(gate_routing, "post_message", post)
    monkeypatch.setattr(gate_routing, "task_name", AsyncMock(return_value="Synthetic task"))
    message = envelope("通过", OP, bound=bound)
    message.payload["channel_context"].update(reply_to="om_gate", explicit_chat_binding=True)
    result = _run(gate_routing.route(message, has_planner=lambda _: True, bus=object(), source=MANAGER_ADDRESS))
    assert result.kind is gate_routing.RouteKind.DELIVERED
    assert post.call_args.kwargs["from_operator"] is bound


@pytest.mark.parametrize("outcome", ["created", "needs_directory"])
def test_group_intent_receipt_omits_private_names(monkeypatch, outcome):
    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
    monkeypatch.setattr(intent_routing.leads_model, "intents_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(intent_routing, "get_pool", lambda: SimpleNamespace(
        fetchrow=AsyncMock(return_value={"id": 1, "state": "pending"}),
        fetchval=AsyncMock(return_value=True)))
    title, project = "Private intent", "Private project"
    build = AsyncMock(return_value={"task_id": "task-synthetic", "intent": {"title": title}})
    if outcome == "needs_directory":
        build.side_effect = intent_routing.intents.NeedsDirectory({"id": 1, "name": project})
    monkeypatch.setattr(intent_routing.intents, "build", build)

    async def check():
        unbound = await intent_routing.route(envelope("建 I-1", OP, bound=False), platform=object())
        refused = unbound.action is None
        for group in (True, False):
            prepared = await intent_routing.route(envelope("建 I-1", OP, group=group), platform=object())
            receipt = await prepared.action()
            assert (title in receipt or project in receipt) is not group
        assert refused

    _run(check())


@pytest.mark.parametrize("tool_name,arguments", [
    ("looper_intents_recognize", {"action": "status", "recognition": 1}),
    ("looper_reminder_cancel", {"id": 1}),
    ("looper_task_hold", {"action": "view", "task_id": "task-synthetic"}),
    ("looper_skill_propose", {"project": "sample", "action": "create", "name": "n", "description": "d",
                              "content": "c", "why": "w"}),
    ("looper_config_export", {}),
])
@pytest.mark.parametrize("entry", ["list", "call", "confirmed"])
def test_private_tools_refused_in_group_at_each_entry(monkeypatch, tool_name, arguments, entry):
    from looper.agents.ops import config as ops_config, intents_recognize, reminders, skill_proposals, task_hold

    tools = {tool.name: tool for tool in (
        intents_recognize.TOOL, *reminders.TOOLS, task_hold.TOOL, skill_proposals.TOOL, *ops_config.TOOLS)}
    tool = tools[tool_name]
    run = AsyncMock(return_value={"private": True})
    tool = replace(tool, run=run)
    ops = ops_service.ManagerOps(ops_service.Platform(bus=object(), task_router=object()), url="http://127.0.0.1:9",
                                 tools=(tool,))
    monkeypatch.setattr(ops, "current_scope", AsyncMock(return_value=ops.scope))
    monkeypatch.setattr(ops, "_record", AsyncMock())
    monkeypatch.setattr(ops_service, "operator_sender_id", AsyncMock(return_value=OP))
    turn = turn_for(None, OP)

    async def check():
        if entry == "list":
            listing = await ops.current_listing(turn)
            assert tool_name not in {item["name"] for item in listing}
        elif entry == "call":
            binding = "group-turn"
            ops.register(turn, binding)
            response = await ops.call(tool_name, arguments, binding=binding)
            assert response["error"]["code"] == "forbidden"
        else:
            pending = ops_service._Pending("pending", tool, arguments, "", "om_this", 0, {})
            with pytest.raises(ops_service._Recorded) as refusal:
                await ops._run_confirmed(pending, turn)
            assert refusal.value.code.value == "forbidden"
        run.assert_not_awaited()

    _run(check())


def test_group_operator_is_refused_by_outbound_code(monkeypatch):
    from looper.agents import outbound, outbound_hook
    from looper.agents.ops import Risk, levels, review

    ops = ops_service.ManagerOps(ops_service.Platform(bus=object(), task_router=object()), url="http://127.0.0.1:9")
    action = outbound.Action("synthetic", outbound.ActionLevel.EXTERNAL, "synthetic", "example", "Example")
    monkeypatch.setattr(ops_service, "operator_sender_id", AsyncMock(return_value=OP))
    monkeypatch.setattr(outbound_hook, "_known", True)
    monkeypatch.setattr(levels, "level_of", AsyncMock(return_value=outbound.ActionLevel.EXTERNAL))
    monkeypatch.setattr(review, "action_of", AsyncMock(return_value=action))
    classifier = AsyncMock(return_value=(outbound.Decision.ALLOW, "approved", (), None))
    monkeypatch.setattr(outbound, "_classify", classifier)
    record = AsyncMock(side_effect=lambda action, origin, decision, reason, signals, failure, run:
                       SimpleNamespace(allowed=decision is outbound.Decision.ALLOW, reason=reason, review_id=None))
    monkeypatch.setattr(outbound, "_record", record)
    monkeypatch.setattr(ops, "_record", AsyncMock())
    monkeypatch.setattr(ops, "_notify_once", AsyncMock())
    _run(ops._outbound_check(SimpleNamespace(name="synthetic"), {}, turn_for(None, OP), Risk.WRITE))
    assert record.call_args.args[-2] is outbound.Failure.NOT_OPERATOR
    classifier.assert_not_awaited()


@pytest.mark.parametrize("sender_type", ["", "unknown"])
def test_lark_native_event_does_not_assume_person(monkeypatch, tmp_path, sender_type):
    from looper.agents.channels import lark_stream

    event = lark_stream._flat_event(json.dumps({
        "header": {"event_type": lark_stream.RECEIVE_EVENT},
        "event": {
            "sender": {"sender_id": {"open_id": OPEN_ID}, "sender_type": sender_type},
            "message": {"chat_id": "oc_group", "chat_type": "group", "message_type": "text",
                        "message_id": "om_native", "content": json.dumps({"text": "@_user_1 继续"}),
                        "mentions": [{"key": "@_user_1", "name": "HelperBot", "id": {"open_id": BOT_OPEN_ID}}]},
        },
    }).encode())
    adapter = LarkChannelAdapter(runtime_root=tmp_path, bot_open_id=BOT_OPEN_ID,
                                 allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
    publish = AsyncMock()
    adapter._bus = SimpleNamespace(publish=publish)
    monkeypatch.setattr(adapter, "_turned_off", AsyncMock(return_value=False))
    monkeypatch.setattr(adapter, "_sender_name", AsyncMock(return_value="Sender"))
    monkeypatch.setattr(adapter._reactions, "add", lambda *_: None)
    _run(adapter._process_lark_event(event))
    message = publish.call_args.args[0]
    assert message.payload["channel_context"].get("sender_kind") != "person"


def test_telegram_sender_chat_is_not_a_person(monkeypatch):
    from looper.agents.channels.telegram import TelegramChannelAdapter

    adapter = TelegramChannelAdapter(bot_token="synthetic",
                                     allowlist=SenderAllowlist("channel-telegram", frozenset({"42"})))
    snapshot = RoutingSnapshot("channel-telegram", "manager", False, {"-100": "manager"})
    adapter._resolve_chat = lambda channel, chat: snapshot.resolve(chat)
    monkeypatch.setattr("looper.agents.channels.telegram.observe_chat", AsyncMock())
    publish = AsyncMock()
    adapter._bus = SimpleNamespace(publish=publish)
    monkeypatch.setattr(adapter, "_turned_off", AsyncMock(return_value=False))
    monkeypatch.setattr(adapter, "_acknowledge", lambda *_: None)
    update = SimpleNamespace(update_id=1, effective_user=SimpleNamespace(id=42, username="", is_bot=False),
                             effective_chat=SimpleNamespace(id=-100),
                             message=SimpleNamespace(message_id=1, text="继续", sender_chat=SimpleNamespace(id=-100)))
    _run(adapter._on_message(update, None))
    message = publish.call_args.args[0]
    assert message.payload["channel_context"]["sender_kind"] != "person"
    assert message.metadata["explicit_chat_binding"] is True


def test_group_gate_button_accepts_answer_as_outside_content(monkeypatch):
    from looper.agents import card_actions

    gate = {"state": "open"}
    card = card_actions.Card("Pick one", (card_actions.Button("One", "token:one"),))
    row = {"token": "token", "kind": "gate", "channel_id": "channel-lark", "chat": "oc_bound_group",
           "allowed": [OP], "handled_at": None, "expired": False, "digest": card_actions._gate_digest(gate),
           "payload": {"card": card.to_dict(), "task_id": "task-synthetic", "label": "approve", "group": True,
                       "answers": {"one": {"text": "One", "agenda_item": "q1", "option": "One"}}}}
    post = AsyncMock(return_value={"delivered": "queued"})
    monkeypatch.setattr(card_actions, "enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(card_actions, "_where_sent", AsyncMock(return_value=True))
    monkeypatch.setattr(card_actions.db_cards, "get", AsyncMock(return_value=row))
    monkeypatch.setattr(card_actions.db_cards, "claim", AsyncMock(return_value=True))
    monkeypatch.setattr(card_actions.db_user_gates, "get", AsyncMock(return_value=gate))
    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
    monkeypatch.setattr(gate_service, "post_message", post)
    monkeypatch.setattr(gate_service, "task_name", AsyncMock(return_value="Synthetic task"))

    async def handle(row, event, choice):
        return await card_actions.press_gate(row, event, choice, bus=object(), has_planner=lambda _: True)

    monkeypatch.setitem(card_actions._handlers, "gate", handle)
    press = card_actions.Press("channel-lark", OP, "token:one", chat="oc_bound_group", message_id="om_gate")
    result = _run(card_actions.press(press))
    assert result.level == "success"
    assert post.call_args.kwargs["from_operator"] is False


@pytest.mark.parametrize("bound", [False, True])
def test_group_gate_command_uses_bound_route_for_trust(monkeypatch, bound):
    from looper.agents import gate_commands

    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
    entry = gate_commands.Entry(1, "task-synthetic", "approve", "step-synthetic", "Synthetic task", "manager")
    monkeypatch.setitem(gate_commands._snapshots, ("*", "channel-lark", "oc_bound_group", OP),
                        (gate_commands.time.monotonic(), [entry]))
    post = AsyncMock(return_value={"delivered": "queued"})
    monkeypatch.setattr(gate_commands, "post_message", post)
    message = envelope("/gate 1 通过", OP, bound=bound)
    _run(gate_commands.handle(message, "/gate 1 通过", has_planner=lambda _: True, bus=object(),
                              source=MANAGER_ADDRESS))
    assert post.call_args.kwargs["from_operator"] is bound


@pytest.mark.parametrize("bound", [False, True])
def test_group_intent_revoke_requires_bound_route(monkeypatch, bound):
    from looper.agents import intent_rule_engine

    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
    lookup = AsyncMock(return_value={"id": 42, **_THIS_CHAT})
    monkeypatch.setattr(intent_routing, "get_pool", lambda: SimpleNamespace(fetchrow=lookup))
    revoke = AsyncMock(return_value={"state": "stopped"})
    monkeypatch.setattr(intent_rule_engine, "revoke", revoke)

    async def check():
        result = await intent_routing.route(envelope("撤销 task-synthetic", OP, bound=bound), platform=object())
        if bound:
            assert "已停止" in await result.action()
            assert revoke.call_args.args[0] == 42
        else:
            assert result.action is None
            lookup.assert_not_awaited()
            revoke.assert_not_awaited()

    _run(check())


_GROUP_HOLD = "无法处理这条回复。请在私聊或控制台查看。"


def test_group_hold_receipt_names_only_this_chat(monkeypatch):
    monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))
    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
    decide = AsyncMock(return_value={"state": "continued"})
    monkeypatch.setattr(cost_hold_routing.cost_holds, "decide", decide)

    async def check():
        monkeypatch.setattr(cost_hold_routing.store, "list_pending",
                            AsyncMock(return_value=[{"id": 9, **_OTHER_CHAT}, _THIS_HOLD]))
        mixed = await cost_hold_routing.route(envelope("继续", OP), platform=object())
        text = await mixed.action()
        assert "C-4" in text and "C-9" not in text and "有多条" not in text
        assert decide.call_args.args[0] == 4

        decide.reset_mock()
        monkeypatch.setattr(cost_hold_routing.store, "list_pending", AsyncMock(return_value=[{"id": 9, **_OTHER_CHAT}]))
        other = await cost_hold_routing.route(envelope("继续", OP), platform=object())
        assert other.action is None and other.reply == _GROUP_HOLD
        assert "C-9" not in other.reply and "9" not in other.reply
        decide.assert_not_awaited()

        monkeypatch.setattr(cost_hold_routing.store, "list_pending", AsyncMock(return_value=[]))
        empty = await cost_hold_routing.route(envelope("继续", OP), platform=object())
        assert empty.reply == other.reply

        monkeypatch.setattr(cost_hold_routing.store, "get", AsyncMock(return_value={
            "id": 4, "state": "pending", "reason": "unanswered", "scope": "schedule_day", **_THIS_CHAT}))
        named = await cost_hold_routing.route(envelope("继续 C-4", OP), platform=object())
        assert "C-4" in await named.action()

        monkeypatch.setattr(cost_hold_routing.store, "get", AsyncMock(return_value={
            "id": 9, "state": "pending", "reason": "unanswered", **_OTHER_CHAT}))
        decide.reset_mock()
        hidden = await cost_hold_routing.route(envelope("继续 C-9", OP), platform=object())
        assert hidden.action is None and hidden.reply == _GROUP_HOLD
        assert "C-9" not in hidden.reply and "9" not in hidden.reply
        decide.assert_not_awaited()

        monkeypatch.setattr(cost_hold_routing.store, "get", AsyncMock(return_value=None))
        missing = await cost_hold_routing.route(envelope("继续 C-3", OP), platform=object())
        assert missing.reply == hidden.reply

    _run(check())


def test_group_revoke_receipt_names_only_this_chat(monkeypatch):
    from looper.agents import intent_rule_engine

    monkeypatch.setattr(operator_identity, "operator_sender_id", AsyncMock(return_value=OP))
    rows = {"task-owned": {"id": 7, **_THIS_CHAT}, "task-other": {"id": 8, **_OTHER_CHAT}}

    async def fetchrow(_sql, task_id):
        return rows.get(task_id)

    monkeypatch.setattr(intent_routing, "get_pool", lambda: SimpleNamespace(fetchrow=fetchrow))
    revoke = AsyncMock(return_value={"state": "stopped"})
    monkeypatch.setattr(intent_rule_engine, "revoke", revoke)

    async def check():
        owned = await intent_routing.route(envelope("撤销 task-owned", OP), platform=object())
        receipt = await owned.action()
        assert "task-owned" in receipt and "已停止" in receipt
        assert revoke.call_args.args[0] == 7

        revoke.reset_mock()
        other = await intent_routing.route(envelope("撤销 task-other", OP), platform=object())
        assert other.action is None and other.reply == intent_routing.CROSS_CHAT_REPLY
        assert "task-other" not in other.reply and "已停止" not in other.reply
        revoke.assert_not_awaited()

        assert await intent_routing.route(envelope("撤销 task-missing", OP), platform=object()) is None

    _run(check())


@pytest.mark.parametrize("label", ["person", "missing", "unknown", "non-person"])
def test_private_chat_classification_and_authorization_match_main(monkeypatch, label):
    """Main's private-chat branch is ``operator_id and origin['sender'] == operator_id``; kind is not read.

    The display switch stays off: classification still sets the speaker, and that speaker is authorized.
    """
    message = envelope("hello", OP, group=False)
    context = message.payload["channel_context"]
    if label == "missing":
        context.pop("sender_kind")
    elif label == "unknown":
        context["sender_kind"] = "not-a-kind"
    elif label == "non-person":
        context["sender_kind"] = "bot"
    monkeypatch.setattr(manager_turn_context.channel_configs, "get_config", AsyncMock(return_value={
        "config": {"operator_sender_id": OP}}))
    monkeypatch.setattr(manager_turn_context.chat_settings, "_turn_context_enabled", False)

    async def check():
        turn = Turn(channel="lark", chat=OP, message_id="om_dm", sender=OP, group=False,
                    channel_id="channel-lark", envelope=message)
        assert await manager_turn_context.prepare(message, turn) is None
        assert turn.speaker is turn_context.SpeakerKind.OPERATOR
        assert ops_service._not_operator(turn) is False

    _run(check())


def test_one_bots_operator_is_not_authorized_on_the_other_bot(monkeypatch):
    async def operator_id(channel_id):
        return {"channel-lark": OP, "channel-lark_bot": OTHER}[channel_id]

    monkeypatch.setattr(ops_service, "operator_sender_id", operator_id)
    message = envelope("继续", OP)

    async def check():
        assert await ops_service._operator_turn(turn_for(message, OP)) is True
        other = Turn(channel="lark_bot", chat="oc_bound_group", message_id="om_this", sender=OP, group=True,
                     channel_id="channel-lark_bot", envelope=message)
        assert await ops_service._operator_turn(other) is False

    _run(check())


def test_thread_reply_authorizes_the_replier_not_the_parent_author(monkeypatch, tmp_path):
    from looper.agents.channels import lark_stream

    parent = LARK_OTHER
    raw = {
        "header": {"event_type": lark_stream.RECEIVE_EVENT},
        "event": {
            "sender": {"sender_id": {"open_id": OPEN_ID}, "sender_type": "user"},
            "message": {
                "chat_id": "oc_group", "chat_type": "group", "message_type": "text", "message_id": "om_reply",
                "parent_id": "om_parent", "root_id": "om_parent", "thread_id": "omt_thread",
                "parent_sender_id": parent,
                "content": json.dumps({"text": "@_user_1 继续"}),
                "mentions": [{"key": "@_user_1", "name": "HelperBot", "id": {"open_id": BOT_OPEN_ID}}],
            },
        },
    }
    flat = lark_stream._flat_event(json.dumps(raw).encode())
    assert flat["sender_id"] == OPEN_ID and flat["reply_to"] == "om_parent" and flat["sender_id"] != parent
    snapshot = RoutingSnapshot("channel-lark", "manager", False, {"oc_group": "manager"})
    adapter = LarkChannelAdapter(runtime_root=tmp_path, bot_open_id=BOT_OPEN_ID,
                                 resolve_chat=lambda channel, chat: snapshot.resolve(chat),
                                 allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID, parent})))
    publish = AsyncMock()
    adapter._bus = SimpleNamespace(publish=publish)
    monkeypatch.setattr("looper.agents.channels.lark.observe_chat", AsyncMock())
    monkeypatch.setattr(adapter, "_turned_off", AsyncMock(return_value=False))
    monkeypatch.setattr(adapter, "_sender_name", AsyncMock(return_value="Replier"))
    adapter._reactions.add = lambda *_args: None

    async def check():
        await adapter._process_lark_event(flat)
        message = publish.call_args.args[0]
        assert message.payload["channel_context"]["sender_id"] == OPEN_ID
        assert message.payload["channel_context"]["reply_to"] == "om_parent"
        assert message.metadata["explicit_chat_binding"] is True
        monkeypatch.setattr(ops_service, "operator_sender_id", AsyncMock(return_value=OPEN_ID))
        replier = Turn(channel="lark", chat="oc_group", message_id="om_reply", sender=OPEN_ID, group=True,
                       channel_id="channel-lark", envelope=message)
        author = Turn(channel="lark", chat="oc_group", message_id="om_reply", sender=parent, group=True,
                      channel_id="channel-lark", envelope=message)
        assert await ops_service._operator_turn(replier) is True
        assert await ops_service._operator_turn(author) is False

    _run(check())


def test_group_settings_stay_on_the_direct_chat_boundary(monkeypatch, tmp_path):
    from looper.agents.failures import FailureTyping
    from looper.agents.ops import Call, ErrorCode, OpError
    from looper.agents.ops import settings as ops_settings

    async def operator_call(_turn):
        return True

    async def typing_mode():
        return FailureTyping.ACT

    async def engine_settings():
        return {"failure_typing": "act"}

    monkeypatch.setattr(ops_service, "operator_call", operator_call)
    monkeypatch.setattr("looper.agents.failures.typing_mode", typing_mode)
    monkeypatch.setattr("looper.agents.v1_domains.engine_settings.settings", engine_settings)
    monkeypatch.setattr("looper.agents.v1_domains.gateway.settings", AsyncMock(return_value={
        "enabled": False, "port": 1, "aliases": []}))
    monkeypatch.setattr(ops_settings.db_profiles, "list_profiles", AsyncMock(return_value=[]))
    monkeypatch.setattr(ops_settings.db_roles, "list_configs", AsyncMock(return_value=[]))
    monkeypatch.setattr(ops_settings, "_read", AsyncMock(return_value={"system": {"values": {}}, "roles": {}}))
    monkeypatch.setattr(ops_settings.scheduler_settings, "settings_view", AsyncMock(return_value={}))
    monkeypatch.setattr(ops_settings.vault, "settings_view", AsyncMock(return_value={"configured": False}))
    monkeypatch.setattr(ops_settings.waits, "settings_view", AsyncMock(return_value={}))
    monkeypatch.setattr(ops_settings.llmrec_settings, "settings_view", AsyncMock(return_value={}))
    platform = SimpleNamespace(runtime_root=tmp_path)

    def call_for(group):
        turn = Turn(channel="lark", chat="oc_bound_group" if group else OP, message_id="m", sender=OP,
                    group=group, channel_id="channel-lark")
        return Call({}, turn, platform)

    async def check():
        with pytest.raises(OpError) as vault_error:
            await ops_settings._vault_operator(call_for(True))
        assert vault_error.value.code is ErrorCode.FORBIDDEN
        with pytest.raises(OpError) as engine_error:
            await ops_settings._engine_operator(call_for(True))
        assert engine_error.value.code is ErrorCode.FORBIDDEN
        assert "engine" not in await ops_settings._view(call_for(True))
        await ops_settings._vault_operator(call_for(False))
        await ops_settings._engine_operator(call_for(False))
        assert (await ops_settings._view(call_for(False)))["engine"] == {"failure_typing": "act"}

    _run(check())


_PROBE_REFUSAL = "only the operator can do this in their own direct chat"


@pytest.mark.parametrize("channel", ["lark", "telegram"])
@pytest.mark.parametrize("case", ["unbound", "bound", "other_group", "other_bot"])
def test_group_confirmation_rechecks_binding(monkeypatch, tmp_path, channel, case):
    from looper.agents import card_actions
    from looper.agents.channels.telegram import TelegramChannelAdapter
    from looper.agents.ops import Audience, RestrictedTool, Risk
    from looper.agents.serve import seed_channel_configs
    from looper.db import system_settings
    from looper.agents.channels import chat_routing
    from tests.db_support import run_db

    spec = {
        "lark": ("lark", "channel-lark", "oc_boundgroup1", "oc_othergroup1", "ou_operator", "channel-lark_bot"),
        "telegram": ("telegram", "channel-telegram", "-1002312001", "-1002312002", "42", "channel-telegram-2"),
    }[channel]
    kind, channel_id, chat, other_chat, sender, other_bot = spec

    async def check(pool):
        await seed_channel_configs(pool)
        await pool.execute(
            "UPDATE channel_configs SET config = config || jsonb_build_object('operator_sender_id', $2::text) "
            "WHERE channel_id = $1", channel_id, sender)
        await chat_routing.bind_chat(channel_id, chat, "manager", pool=pool)
        await system_settings.put_settings({card_actions.ENABLED_KEY: "true"}, pool=pool)
        ran = []

        async def run(_call):
            ran.append(True)
            return {"done": True}

        async def escalate(_call):
            return "apply the synthetic change"

        tool = RestrictedTool(
            name="looper_group_probe", description="synthetic",
            schema={"type": "object", "additionalProperties": False, "properties": {}}, risk=Risk.WRITE, run=run,
            escalate=escalate, audience=Audience.OPERATOR, refusal=_PROBE_REFUSAL)
        ops = ops_service.ManagerOps(ops_service.Platform(bus=None, task_router=None), url="http://127.0.0.1:9",
                                     tools=(tool,))
        monkeypatch.setitem(card_actions._handlers, "confirmation", ops.press)
        context = {"sender_id": sender, "sender_kind": "person", "chat_id": chat,
                   "chat_type": "group" if kind != "telegram" else "supergroup", "message_id": "m-ask"}
        if kind == "telegram":
            context["user_id"] = sender
        message = MessageEnvelope.create(
            source=channel_address(kind, channel_id), target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
            payload={"text": "do it", "channel_context": context}, metadata={"explicit_chat_binding": True})
        turn = Turn(channel=kind, chat=chat, message_id="m-ask", sender=sender, group=True, channel_id=channel_id,
                    envelope=message, speaker=turn_context.SpeakerKind.OPERATOR)
        binding = "ask"
        ops.begin_turn(turn, binding=binding)
        asked = await ops.call(tool.name, {}, binding=binding)
        ops.end_turn(turn)
        assert asked["status"] == "needs_confirmation", asked
        assert len(turn.cards) == 1
        value = next(button["value"] for button in turn.cards[0]["buttons"] if button["value"].endswith(":confirm"))
        if case == "unbound":
            await chat_routing.unbind_chat(channel_id, chat, pool=pool)
        seen = {}

        if kind == "lark":
            press_channel = other_bot if case == "other_bot" else channel_id
            press_type = "lark_bot" if case == "other_bot" else "lark"

            class _Quiet:
                pass

            adapter = LarkChannelAdapter(
                runtime_root=tmp_path, bot_open_id=BOT_OPEN_ID, transport=_Quiet(), channel_type=press_type,
                channel_id=press_channel, allowlist=SenderAllowlist(press_channel, frozenset({sender})))
            response = await adapter._card_action({
                "operator_id": sender, "chat_id": other_chat if case == "other_group" else chat, "value": value,
                "message_id": ""})
            seen["toast"] = response["toast"]["content"]
            seen["card"] = json.dumps(response.get("card") or {}, ensure_ascii=False)
        else:
            press_channel = other_bot if case == "other_bot" else channel_id
            adapter = TelegramChannelAdapter(
                bot_token="synthetic", channel_id=press_channel,
                allowlist=SenderAllowlist(press_channel, frozenset({sender})))
            edited = []

            async def edit_message_text(**kwargs):
                edited.append(kwargs.get("text") or "")

            adapter._app = SimpleNamespace(bot=SimpleNamespace(edit_message_text=edit_message_text))
            query = SimpleNamespace(data=value, answer=AsyncMock(), message=SimpleNamespace(message_id=1))
            chat_id = int(other_chat if case == "other_group" else chat)
            await adapter._on_button(SimpleNamespace(
                callback_query=query, effective_user=SimpleNamespace(id=int(sender)),
                effective_chat=SimpleNamespace(id=chat_id)), None)
            seen["toast"] = query.answer.await_args.kwargs["text"]
            seen["card"] = "\n".join(edited)

        row = await pool.fetchrow("SELECT handled_at, outcome FROM card_actions")
        ok = await pool.fetchval(
            "SELECT count(*) FROM manager_actions WHERE tool = 'looper_group_probe' AND status = 'ok'")
        if case == "bound":
            assert ran and ok == 1 and row["outcome"] == "ok" and row["handled_at"] is not None
            assert "已执行" in seen["card"]
        else:
            assert ran == [] and ok == 0 and row["handled_at"] is None
            assert ops._pending
            if case == "unbound":
                refusal = f"❌ 没有执行：{_PROBE_REFUSAL}"
                assert seen["toast"] == refusal and refusal in seen["card"]
            elif case == "other_group":
                assert seen["toast"] == card_actions.ELSEWHERE
            else:
                assert seen["toast"] == card_actions.HANDLED

    run_db(check, monkeypatch, timeout=40)
