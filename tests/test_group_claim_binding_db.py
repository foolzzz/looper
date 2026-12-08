"""A group confirmation claims its card only while that chat's binding still names the card's manager.

The binding is read on the claim's connection, after the card row is locked and before it is marked handled.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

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
        assert claimed is False
        handled = await pool.fetchval("SELECT handled_at FROM card_actions WHERE token = $1", token)
        assert handled is None

    run_db(check, monkeypatch, timeout=40, max_size=4)


def test_claim_with_binding_required_succeeds_while_the_chat_stays_bound(monkeypatch):
    async def check(pool):
        await _bound(pool)
        await _card(pool, "tok-bound")
        assert await db_cards.claim("tok-bound", by=SENDER, via="button", choice="confirm", outcome="running",
                                    require_binding=True) is True
        assert await pool.fetchval("SELECT handled_at FROM card_actions WHERE token = 'tok-bound'") is not None

    run_db(check, monkeypatch, timeout=30)


def test_claim_without_binding_requirement_succeeds_after_unbind(monkeypatch):
    async def check(pool):
        await _bound(pool)
        await _card(pool, "tok-direct")
        assert await chat_routing.unbind_chat(CHANNEL, CHAT, pool=pool) is True
        assert await db_cards.claim("tok-direct", by=SENDER, via="button", choice="confirm", outcome="running",
                                    require_binding=False) is True
        assert await pool.fetchval("SELECT handled_at FROM card_actions WHERE token = 'tok-direct'") is not None

    run_db(check, monkeypatch, timeout=30)


def test_claim_fails_when_the_binding_manager_differs(monkeypatch):
    async def check(pool):
        await _bound(pool)
        await _card(pool, "tok-other-manager", manager_id="manager-other")
        assert await db_cards.claim("tok-other-manager", by=SENDER, via="button", choice="confirm",
                                    outcome="running", require_binding=True) is False
        assert await pool.fetchval("SELECT handled_at FROM card_actions WHERE token = 'tok-other-manager'") is None

    run_db(check, monkeypatch, timeout=30)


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

    async def claim(*_args, **kwargs):
        seen["require_binding"] = kwargs.get("require_binding", False)
        return True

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
            return True

        async def still_bound(*_args, **_kwargs):
            return True

        monkeypatch.setattr(db_cards, "claim", claim)
        monkeypatch.setattr(ops_service, "_group_confirmation_still_bound", still_bound)
        answer = await _press(ops, asker, "oc_claimedchat1", "confirm", seen)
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
            return False

        async def still_bound(*_args, **_kwargs):
            return True

        async def get(_token):
            return {"handled_at": None, "expired": False}

        monkeypatch.setattr(db_cards, "claim", claim)
        monkeypatch.setattr(db_cards, "get", get)
        monkeypatch.setattr(ops_service, "_group_confirmation_still_bound", still_bound)
        event = card_actions.Press("channel-lark", "ou_operator", "tok-race:confirm", chat="oc_group")
        answer = await ops.press(row, event, "confirm")
        assert answer.toast == f"❌ 没有执行：{tool.refusal}"
        assert asker.chat_key in ops._pending

    asyncio.run(check())
