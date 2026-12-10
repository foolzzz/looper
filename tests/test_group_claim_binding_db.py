"""A group confirmation claims its card only while that chat's binding still names the card's manager.

The binding is read on the claim's connection, after the card row is locked and before it is marked handled.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import asyncpg
import pytest

from looper.agents import card_actions
from looper.agents.ops import Audience, RestrictedTool, Risk, Turn
from looper.agents.ops import service as ops_service
from looper.db import card_actions as db_cards
from looper.agents.channels import chat_routing
from looper.agents.serve import seed_channel_configs
from tests.db_support import run_db

CHANNEL = "channel-telegram"
CHAT = "-1002312001"
SENDER = "424242"


async def _card(pool, token, *, manager_id="manager", chat=CHAT):
    await db_cards.create(token=token, kind="confirmation", subject=token, digest="digest", payload={},
                          manager_id=manager_id, channel_id=CHANNEL, chat=chat, allowed=[SENDER],
                          ttl=timedelta(minutes=10), pool=pool)


async def _bound(pool):
    await seed_channel_configs(pool)
    await chat_routing.bind_chat(CHANNEL, CHAT, "manager", pool=pool)


def test_claim_fails_when_unbind_commits_after_the_row_lock(monkeypatch):
    """Release point 1 is ``after_row_lock`` (event ``row_locked``). Release point 2 is ``after_unbind_commit``
    (event ``unbind_committed``). No sleep: the unbind commits while the claim holds the card row."""

    async def check(pool):
        await _bound(pool)
        token = "tok-unbind-after-lock"
        await _card(pool, token)
        row_locked = asyncio.Event()
        unbind_committed = asyncio.Event()

        async def after_row_lock():
            row_locked.set()
            async with asyncio.timeout(20):
                await unbind_committed.wait()

        claim = asyncio.create_task(db_cards.claim(
            token, by=SENDER, via="button", choice="confirm", outcome="running",
            require_binding=True, after_row_lock=after_row_lock))
        async with asyncio.timeout(20):
            await row_locked.wait()
        assert await chat_routing.unbind_chat(CHANNEL, CHAT, pool=pool) is True
        unbind_committed.set()
        async with asyncio.timeout(20):
            claimed = await claim
        assert claimed is None
        handled = await pool.fetchval("SELECT handled_at FROM card_actions WHERE token = $1", token)
        assert handled is None

    run_db(check, monkeypatch, timeout=40, max_size=4)


def test_claim_with_binding_required_succeeds_while_the_chat_stays_bound(monkeypatch):
    async def check(pool):
        await _bound(pool)
        await _card(pool, "tok-bound")
        assert await db_cards.claim("tok-bound", by=SENDER, via="button", choice="confirm", outcome="running",
                                    require_binding=True) is not None
        assert await pool.fetchval("SELECT handled_at FROM card_actions WHERE token = 'tok-bound'") is not None

    run_db(check, monkeypatch, timeout=30)


def test_claim_without_binding_requirement_succeeds_after_unbind(monkeypatch):
    async def check(pool):
        await _bound(pool)
        await _card(pool, "tok-direct")
        assert await chat_routing.unbind_chat(CHANNEL, CHAT, pool=pool) is True
        assert await db_cards.claim("tok-direct", by=SENDER, via="button", choice="confirm", outcome="running",
                                    require_binding=False) is not None
        assert await pool.fetchval("SELECT handled_at FROM card_actions WHERE token = 'tok-direct'") is not None

    run_db(check, monkeypatch, timeout=30)


def test_claim_fails_when_the_binding_manager_differs(monkeypatch):
    async def check(pool):
        await _bound(pool)
        await _card(pool, "tok-other-manager", manager_id="manager-other")
        assert await db_cards.claim("tok-other-manager", by=SENDER, via="button", choice="confirm",
                                    outcome="running", require_binding=True) is None
        assert await pool.fetchval("SELECT handled_at FROM card_actions WHERE token = 'tok-other-manager'") is None

    run_db(check, monkeypatch, timeout=30)


def test_press_cannot_claim_a_card_whose_location_changed_after_authorization(monkeypatch):
    async def check(pool):
        await _bound(pool)
        token = "tok-moved"
        await _card(pool, token, chat="unrecorded-delivery")
        await db_cards.bind(token, "message", CHAT, pool=pool)
        result = await db_cards.claim(token, by=SENDER, via="button", choice="confirm", outcome="running",
                                      press_location=("unrecorded-delivery", None), require_binding=True)
        assert result is None
        assert (await db_cards.get(token))["handled_at"] is None

    run_db(check, monkeypatch, timeout=30)


@pytest.mark.parametrize("change", ["unbind", "rebind"])
def test_binding_cannot_change_between_its_read_and_the_claim_commit(monkeypatch, change):
    async def check(pool):
        await _bound(pool)
        token = "tok-binding-locked"
        await _card(pool, token)
        binding_read = asyncio.Event()
        release_claim = asyncio.Event()

        async def after_binding_read():
            binding_read.set()
            async with asyncio.timeout(10):
                await release_claim.wait()

        claim = asyncio.create_task(db_cards.claim(
            token, by=SENDER, via="button", choice="confirm", outcome="running",
            require_binding=True, after_binding_read=after_binding_read))
        async with asyncio.timeout(10):
            await binding_read.wait()
        try:
            # NOWAIT proves the writer cannot acquire its row lock while the claim is paused.
            writer_lock = "FOR UPDATE" if change == "unbind" else "FOR NO KEY UPDATE"
            with pytest.raises(asyncpg.LockNotAvailableError):
                await pool.fetchrow("SELECT 1 FROM manager_chat_bindings WHERE channel_id=$1 AND chat_id=$2 "
                                    f"{writer_lock} NOWAIT", CHANNEL, CHAT)
        finally:
            release_claim.set()
            async with asyncio.timeout(10):
                claimed = await claim
        assert claimed.chat == CHAT
        if change == "unbind":
            assert await chat_routing.unbind_chat(CHANNEL, CHAT, pool=pool)
        else:
            await pool.execute(
                "INSERT INTO managers (id, name, system_prompt) VALUES ('manager-other', 'Other', 'Other manager')")
            await chat_routing.bind_chat(CHANNEL, CHAT, "manager-other", pool=pool)
        await _card(pool, "tok-next")
        assert await db_cards.claim("tok-next", by=SENDER, via="button", choice="confirm",
                                    outcome="running", require_binding=True) is None

    run_db(check, monkeypatch, timeout=30, max_size=4)


def _operator_tool():
    async def run(_call):
        return {"done": True}

    async def escalate(_call):
        return "apply the synthetic change"

    return RestrictedTool(
        name="looper_group_probe", description="synthetic",
        schema={"type": "object", "additionalProperties": False, "properties": {}}, risk=Risk.WRITE, run=run,
        escalate=escalate, audience=Audience.OPERATOR, refusal="only the operator can do this")


def _press(ops, asker, row_chat, choice, seen):
    pending = ops_service._Pending("c-press", _operator_tool(), {}, "block", "m-ask", 0.0, {}, card="tok-press",
                                   asker=asker)
    ops._pending[asker.chat_key] = pending
    card = card_actions.Card("block", (card_actions.Button("确认", "tok-press:confirm", "primary"),
                                       card_actions.Button("取消", "tok-press:cancel")))
    row = {"token": "tok-press", "chat": row_chat, "digest": ops_service._digest(pending),
           "payload": {"chat_key": list(asker.chat_key), "card": card.to_dict()}}

    async def run_pressed(_pending, turn, settled):
        seen["chat"] = turn.chat
        return settled

    ops._run_pressed = run_pressed
    event = card_actions.Press(asker.channel_id or "", asker.sender or "", f"tok-press:{choice}",
                               chat=asker.chat or "")
    return ops.press(row, event, choice)


def test_press_runs_in_the_claimed_card_chat(monkeypatch):
    async def check():
        ops = ops_service.ManagerOps(ops_service.Platform(bus=None, task_router=None), url="http://127.0.0.1:9",
                                     tools=(_operator_tool(),))
        asker = Turn(channel="lark", chat="archived-chat", message_id="m-ask", sender="ou_operator", group=True,
                     channel_id="channel-lark")
        seen = {}

        async def claim(*_args, **kwargs):
            seen["require_binding"] = kwargs.get("require_binding", False)
            if kwargs["press_location"][0]:
                return db_cards.ClaimedCard("oc_claimedchat1")
            return db_cards.ClaimedCard(None)

        monkeypatch.setattr(db_cards, "claim", claim)
        answer = await _press(ops, asker, "oc_preclaimchat1", "confirm", seen)
        await answer.later
        assert seen["require_binding"] is True
        assert seen["chat"] == "oc_claimedchat1"

        direct = Turn(channel="lark", chat="oc_direct", message_id="m-dm", sender="ou_operator", group=False,
                      channel_id="channel-lark")
        seen.clear()
        answer = await _press(ops, direct, "", "confirm", seen)
        await answer.later
        assert seen["require_binding"] is False
        assert seen["chat"] == "oc_direct"

        seen.clear()
        answer = await _press(ops, asker, "oc_claimedchat1", "cancel", seen)
        assert answer.toast == "已取消"
        assert seen["require_binding"] is False

    asyncio.run(check())


def test_unhandled_binding_refusal_is_not_the_handled_toast(monkeypatch):
    async def check():
        tool = _operator_tool()
        ops = ops_service.ManagerOps(ops_service.Platform(bus=None, task_router=None), url="http://127.0.0.1:9",
                                     tools=(tool,))
        asker = Turn(channel="lark", chat="oc_group", message_id="m-ask", sender="ou_operator", group=True,
                     channel_id="channel-lark")
        pending = ops_service._Pending("c-race", tool, {}, "block", "m-ask", 0.0, {}, card="tok-race", asker=asker)
        ops._pending[asker.chat_key] = pending
        card = card_actions.Card("block", (card_actions.Button("确认", "tok-race:confirm", "primary"),))
        row = {"token": "tok-race", "chat": "oc_group", "digest": ops_service._digest(pending),
               "payload": {"chat_key": list(asker.chat_key), "card": card.to_dict()}}

        async def claim(*_args, **kwargs):
            assert kwargs.get("require_binding") is True
            return None

        async def get(_token):
            return {"handled_at": None, "expired": False}

        monkeypatch.setattr(db_cards, "claim", claim)
        monkeypatch.setattr(db_cards, "get", get)
        event = card_actions.Press("channel-lark", "ou_operator", "tok-race:confirm", chat="oc_group")
        answer = await ops.press(row, event, "confirm")
        assert answer.toast == f"❌ 没有执行：{tool.refusal}"
        assert asker.chat_key in ops._pending

    asyncio.run(check())


def test_any_audience_tool_confirmation_requires_binding_on_typed_and_button_paths(monkeypatch):
    """For an Audience.ANY tool in an unbound group, typed and button confirmations both refuse."""
    from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
    from looper.agents.ops import Tool
    from looper.agents.turn_context import SpeakerKind
    from looper.db import system_settings

    async def check(pool):
        await seed_channel_configs(pool)
        await pool.execute(
            "UPDATE channel_configs SET config = config || jsonb_build_object('operator_sender_id', $2::text) "
            "WHERE channel_id = $1", "channel-lark", "ou_operator")
        await chat_routing.bind_chat("channel-lark", "oc_boundgroup1", "manager", pool=pool)
        await system_settings.put_settings({card_actions.ENABLED_KEY: "true"}, pool=pool)
        ran: list[bool] = []

        async def run(_call):
            ran.append(True)
            return {"done": True}

        async def escalate(_call):
            return "delete the synthetic project"

        tool = Tool("looper_any_probe", "synthetic", {"type": "object", "additionalProperties": False, "properties": {}},
                    Risk.WRITE, run, escalate=escalate)
        ops = ops_service.ManagerOps(ops_service.Platform(bus=None, task_router=None), url="http://127.0.0.1:9",
                                     tools=(tool, ops_service.CONFIRM))
        envelope = MessageEnvelope.create(
            source=channel_address("lark", "channel-lark"), target=MANAGER_ADDRESS,
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "delete", "channel_context": {
                "sender_id": "ou_operator", "sender_kind": "person", "chat_id": "oc_boundgroup1",
                "chat_type": "group", "message_id": "m-ask"}},
            metadata={"explicit_chat_binding": True})
        turn = Turn(channel="lark", chat="oc_boundgroup1", message_id="m-ask", sender="ou_operator", group=True,
                    channel_id="channel-lark", envelope=envelope, speaker=SpeakerKind.OPERATOR)
        ops.begin_turn(turn, binding="ask")
        asked = await ops.call(tool.name, {}, binding="ask")
        ops.end_turn(turn)
        assert asked["status"] == "needs_confirmation"
        pending = ops._pending[turn.chat_key]
        assert pending.card is not None

        # Unbind the group: both button and typed confirmations must now refuse (and not crash on plain Tool).
        assert await chat_routing.unbind_chat("channel-lark", "oc_boundgroup1", pool=pool) is True
        row = await db_cards.get(pending.card)
        event = card_actions.Press("channel-lark", "ou_operator", f"{pending.card}:confirm", chat="oc_boundgroup1")
        button_ans = await ops.press(row, event, "confirm")
        assert button_ans.level == "error" and button_ans.later is None and ran == []

        confirm_turn = Turn(channel="lark", chat="oc_boundgroup1", message_id="m-yes", sender="ou_operator", group=True,
                            channel_id="channel-lark", envelope=envelope, speaker=SpeakerKind.OPERATOR)
        ops.begin_turn(confirm_turn, binding="yes")
        typed_ans = await ops.call(ops_service.CONFIRM_TOOL, {"confirmation_id": asked["confirmation_id"]}, binding="yes")
        ops.end_turn(confirm_turn)
        assert typed_ans["status"] == "error" and typed_ans["error"]["code"] == "forbidden" and ran == []

    run_db(check, monkeypatch, timeout=40)


def test_run_confirmed_refuses_when_operator_identity_changes_after_card_creation(monkeypatch):
    """Defense-in-depth re-check in _run_confirmed refuses even after card claim if operator_sender_id changed."""
    from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
    from looper.agents.turn_context import SpeakerKind
    from looper.db import system_settings

    async def check(pool):
        await seed_channel_configs(pool)
        await pool.execute(
            "UPDATE channel_configs SET config = config || jsonb_build_object('operator_sender_id', $2::text) "
            "WHERE channel_id = $1", "channel-lark", "ou_operator")
        await chat_routing.bind_chat("channel-lark", "oc_boundgroup1", "manager", pool=pool)
        await system_settings.put_settings({card_actions.ENABLED_KEY: "true"}, pool=pool)
        ran: list[bool] = []

        async def run(_call):
            ran.append(True)
            return {"done": True}

        async def escalate(_call):
            return "apply sensitive operator change"

        tool = RestrictedTool(
            name="looper_group_probe", description="synthetic",
            schema={"type": "object", "additionalProperties": False, "properties": {}}, risk=Risk.WRITE, run=run,
            escalate=escalate, audience=Audience.OPERATOR, refusal="only the operator can do this")
        ops = ops_service.ManagerOps(ops_service.Platform(bus=None, task_router=None), url="http://127.0.0.1:9",
                                     tools=(tool, ops_service.CONFIRM))
        envelope = MessageEnvelope.create(
            source=channel_address("lark", "channel-lark"), target=MANAGER_ADDRESS,
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "do it", "channel_context": {
                "sender_id": "ou_operator", "sender_kind": "person", "chat_id": "oc_boundgroup1",
                "chat_type": "group", "message_id": "m-ask"}},
            metadata={"explicit_chat_binding": True})
        turn = Turn(channel="lark", chat="oc_boundgroup1", message_id="m-ask", sender="ou_operator", group=True,
                    channel_id="channel-lark", envelope=envelope, speaker=SpeakerKind.OPERATOR)
        ops.begin_turn(turn, binding="ask")
        asked = await ops.call(tool.name, {}, binding="ask")
        ops.end_turn(turn)
        assert asked["status"] == "needs_confirmation"
        token = ops._pending[turn.chat_key].card
        assert token is not None

        # Operator identity changes before the old operator presses the card button.
        # Card allow-list and chat binding still pass, so _run_confirmed's re-check is the load-bearing guard.
        await pool.execute(
            "UPDATE channel_configs SET config = config || jsonb_build_object('operator_sender_id', $2::text) "
            "WHERE channel_id = $1", "channel-lark", "ou_other_operator")
        row = await db_cards.get(token)
        event = card_actions.Press("channel-lark", "ou_operator", f"{token}:confirm", chat="oc_boundgroup1")
        answer = await ops.press(row, event, "confirm")
        assert answer.later is not None
        settled = await answer.later
        assert ran == []
        assert "没有执行" in settled.text
        assert (await db_cards.get(token))["outcome"] == "error"

    run_db(check, monkeypatch, timeout=40)
