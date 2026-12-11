"""A group decides a spend hold only when that hold has exactly one chat and it is this chat.

The owner is read again inside the transaction that decides the hold. A global-day or role-day hold has no
single chat, even when one of its tasks was asked for here.
"""

from __future__ import annotations

from types import SimpleNamespace

from looper.agents import cost_guard, cost_hold_routing, intent_routing
from looper.agents import cost_guard_settings as settings
from looper.agents.cost_guard_settings import Config, Mode
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType, manager_address
from looper.agents.serve import seed_channel_configs
from looper.db import cost_holds as store
from tests.db_support import run_db

CHAT = "-1002312001"
OPERATOR = "424242"
TASK = "task-onechat"


def message(text, *, chat=CHAT, sender=OPERATOR):
    context = {"chat_id": chat, "sender_id": sender, "user_id": sender, "sender_kind": "person",
               "message_id": "m-hold"}
    return MessageEnvelope.create(source=AgentAddress("channel", "channel-telegram", "telegram"),
                                  target=manager_address("manager"), message_type=MessageType.USER_MESSAGE,
                                  payload={"text": text, "channel_context": context},
                                  metadata={"explicit_chat_binding": True})


async def stop(pool, hold_id):
    result = await cost_hold_routing.route(message(f"停 C-{hold_id}"), platform=SimpleNamespace(bus=None))
    if result is None:
        return None
    if result.action is not None:
        return await result.action()
    return result.reply


def test_group_hold_requires_one_chat_owner_inside_the_decision(monkeypatch):
    async def check(pool):
        await seed_channel_configs(pool)
        await pool.execute("UPDATE channel_configs SET config = config || '{\"operator_sender_id\":\"424242\"}'::jsonb "
                           "WHERE channel_id = 'channel-telegram'")
        await pool.execute("INSERT INTO projects (id, name) VALUES ('p-cross', 'Cross')")
        await pool.execute("INSERT INTO tasks (id, project_id, requirement, status, origin_channel_id, chat_id, "
                           "chat_kind, chat_group) VALUES ($1, 'p-cross', 'Synthetic', 'running', "
                           "'channel-telegram', $2, 'chat', true)", TASK, CHAT)
        task_hold, _ = await store.create_hold("task", TASK, "provider_priced_usd", 2, 1, "budget",
                                               task_id=TASK, estimate_usd=8, pool=pool)
        global_hold, _ = await store.create_hold("global_day", "global", "provider_priced_usd", 2, 1, "budget",
                                                 task_id=TASK, estimate_usd=17, pool=pool)
        role_hold, _ = await store.create_hold("role_day", "outbound_check", "provider_priced_usd", 2, 1, "budget",
                                               task_id=TASK, estimate_usd=19, pool=pool)
        monkeypatch.setattr(cost_guard, "_guard", cost_guard.Guard(Config(mode=Mode.ENFORCE)))
        monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))

        result = await cost_hold_routing.route(message(f"继续 C-{task_hold['id']}"), platform=SimpleNamespace(bus=None))
        assert result is not None and result.action is not None
        assert await result.action() == cost_hold_routing._GROUP_HOLD
        assert await pool.fetchval("SELECT state FROM cost_holds WHERE id = $1", task_hold["id"]) == "pending"

        bare = await cost_hold_routing.route(message("继续"), platform=SimpleNamespace(bus=None))
        assert bare is not None and bare.action is not None
        assert await bare.action() == cost_hold_routing._GROUP_HOLD
        assert await pool.fetchval("SELECT state FROM cost_holds WHERE id = $1", task_hold["id"]) == "pending"

        result = await cost_hold_routing.route(message("停"), platform=SimpleNamespace(bus=None))
        assert result is not None and result.action is not None
        accepted = await result.action()
        assert accepted == f"C-{task_hold['id']} 已停下。"
        assert await pool.fetchval("SELECT state FROM cost_holds WHERE id = $1", task_hold["id"]) == "stopped"

        sentence = intent_routing.CROSS_CHAT_REPLY
        for hold, amount in ((global_hold, "17"), (role_hold, "19")):
            refused = await stop(pool, hold["id"])
            assert refused == sentence
            assert str(hold["id"]) not in refused and amount not in refused and TASK not in refused
            assert await pool.fetchval("SELECT state FROM cost_holds WHERE id = $1", hold["id"]) == "pending"

    run_db(check, monkeypatch, timeout=40)


def test_group_spend_reply_does_not_disclose_existence_or_settlement(monkeypatch):
    async def check(pool):
        await seed_channel_configs(pool)
        await pool.execute("UPDATE channel_configs SET config = config || '{\"operator_sender_id\":\"424242\"}'::jsonb "
                           "WHERE channel_id = 'channel-telegram'")
        await pool.execute("INSERT INTO projects (id, name) VALUES ('p-hold', 'Hold')")
        await pool.execute("INSERT INTO tasks (id, project_id, requirement, status, origin_channel_id, chat_id, "
                           "chat_kind, chat_group) VALUES ($1, 'p-hold', 'Synthetic', 'running', "
                           "'channel-telegram', $2, 'chat', true)", TASK, CHAT)
        hold, _ = await store.create_hold("task", TASK, "provider_priced_usd", 2, 1, "budget",
                                          task_id=TASK, estimate_usd=8, pool=pool)
        monkeypatch.setattr(cost_guard, "_guard", cost_guard.Guard(Config(mode=Mode.ENFORCE)))
        monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))
        command = f"停 C-{hold['id']}"

        async def respond(envelope):
            result = await cost_hold_routing.route(envelope, platform=SimpleNamespace(bus=None))
            assert result is not None
            return await result.action() if result.action else result.reply

        pending = await respond(message(command, chat="-1002312009"))
        missing = await respond(message("停 C-9223372036854775807"))
        unauthorized = await respond(message(command, sender="7"))
        # Prepare while pending and execute after settlement to exercise the locked state check.
        prepared = await cost_hold_routing.route(message(command), platform=SimpleNamespace(bus=None))
        assert prepared is not None and prepared.action is not None
        assert await stop(pool, hold["id"]) == f"C-{hold['id']} 已停下。"
        settled = await respond(message(command))
        assert pending == missing == unauthorized == settled == await prepared.action() == intent_routing.CROSS_CHAT_REPLY

    run_db(check, monkeypatch, timeout=40)
