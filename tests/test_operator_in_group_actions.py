"""The operator's own turn may take class-1 actions in a bound group. Private context stays out.

Identity is the event sender. A bot or app principal is not a person, and a quote is not a sender.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import (
    attention, cost_hold_routing, cost_manager, gate_routing, gate_service, manager_persona_context,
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


def envelope(text, sender, *, kind="person", quote=None, group=True):
    context = {"sender_id": sender, "sender_kind": kind, "chat_id": "oc_bound_group" if group else OP,
               "chat_type": "group" if group else "p2p", "message_id": "om_this"}
    payload = {"text": text, "channel_context": context}
    if quote is not None:
        payload["quote_ref"] = quote
    return MessageEnvelope.create(source=channel_address("lark", "channel-lark"), target=MANAGER_ADDRESS,
                                  message_type=MessageType.USER_MESSAGE, payload=payload)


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
        monkeypatch.setattr(cost_hold_routing.store, "list_pending", AsyncMock(return_value=[{"id": 4}]))
        decide = AsyncMock(return_value={"state": "continued"})
        monkeypatch.setattr(cost_hold_routing.cost_holds, "decide", decide)

        assert await gate_service.sender_is_operator(
            "channel-lark", "lark", group=True, sender=OTHER, principal_kind="person") is False
        assert await gate_service.sender_is_operator(
            "channel-lark", "lark", group=True, sender=OP, principal_kind="person") is True
        assert await gate_service.sender_is_operator(
            "channel-lark", "lark", group=False, sender=OP) is True

        refused = await cost_hold_routing.route(envelope("继续", OTHER), platform=SimpleNamespace())
        assert refused is not None and refused.action is None and refused.reply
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
        assert await cost_manager.admit(guard, launch) is True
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
                "channel-lark", "lark", group=True, sender=OP, principal_kind=kind) is False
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
        adapter = LarkChannelAdapter(runtime_root=tmp_path, bot_open_id=BOT_OPEN_ID,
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
        assert by_sender[OPEN_ID].payload["channel_context"]["sender_kind"] == "person"
        monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))
        monkeypatch.setattr(cost_hold_routing.operator_identity, "operator_sender_id", AsyncMock(return_value=OPEN_ID))
        monkeypatch.setattr(cost_hold_routing.store, "list_pending", AsyncMock(return_value=[{"id": 4}]))
        decide = AsyncMock(return_value={"state": "continued"})
        monkeypatch.setattr(cost_hold_routing.cost_holds, "decide", decide)
        allowed = await cost_hold_routing.route(by_sender[OPEN_ID], platform=SimpleNamespace())
        refused = await cost_hold_routing.route(by_sender[LARK_OTHER], platform=SimpleNamespace())
        assert allowed is not None and allowed.action is not None
        assert "继续" in await allowed.action()
        assert refused is not None and refused.action is None and refused.reply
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
