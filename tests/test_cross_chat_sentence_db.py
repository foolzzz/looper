"""A cross-chat intent or spend reply is one fixed sentence and names nothing it refused."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

from looper.agents import cost_hold_routing, intent_routing
from looper.agents import cost_guard_settings as settings
from looper.agents.cost_guard_settings import Config, Mode
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType, manager_address
from looper.db import projects
from tests import leads_support as leads
from tests import subscription_support as stream
from tests.db_support import run_db

CHAT_A = "-1002312001"
CHAT_B = "-1002312002"
OPERATOR = "424242"
QUOTE = "om-cross-chat-build"
RETRY = "om-cross-chat-retry"
REJECT = "om-cross-chat-reject"
_TASK = "task-crosschat"
_LEAKS = (QUOTE, RETRY, REJECT, _TASK, "17", "C-9", "I-", "已建", "已驳回", "重试", "花费")


def message(text, chat, *, quote=None):
    context = {"chat_id": chat, "sender_id": OPERATOR, "user_id": OPERATOR, "sender_kind": "person",
               "message_id": "m-reply"}
    if quote is not None:
        context["reply_to_message_id"] = quote
    return MessageEnvelope.create(source=AgentAddress("channel", "channel-telegram", "telegram"),
                                  target=manager_address("manager"), message_type=MessageType.USER_MESSAGE,
                                  payload={"text": text, "channel_context": context},
                                  metadata={"explicit_chat_binding": True})


async def reply(envelope):
    result = await intent_routing.route(envelope, platform=object())
    if result is None:
        return None
    if result.action is not None:
        return await result.action()
    return result.reply


async def ready(pool):
    await stream.source(pool)
    await stream.lark_targets(pool)
    await pool.execute("INSERT INTO system_settings (key, value) VALUES ('intents.enabled', 'true')")
    await pool.execute("UPDATE channel_configs SET config = config || '{\"operator_sender_id\":\"424242\"}'::jsonb "
                       "WHERE channel_id = 'channel-telegram'")


async def one_intent(pool):
    event = await stream.add(pool, "Synthetic request", sent_at=datetime.now(timezone.utc))
    return await leads.intent(pool, [event])


async def post(pool, intent_id, external_id):
    await pool.execute("INSERT INTO intent_posts (intent_id, kind, channel_id, chat, text, state, external_id) "
                       "VALUES ($1, 'push', 'channel-telegram', $2, 'Synthetic push', 'sent', $3)",
                       intent_id, CHAT_A, external_id)


def test_cross_chat_create_retry_reject_and_cost_share_one_sentence(monkeypatch, tmp_path):
    async def check(pool):
        await ready(pool)
        pending = await one_intent(pool)
        tasked = await one_intent(pool)
        rejected = await one_intent(pool)
        await post(pool, pending, QUOTE)
        await post(pool, tasked, RETRY)
        await post(pool, rejected, REJECT)
        project = await projects.create_project(name="Synthetic project", work_dir=str(tmp_path))
        await pool.execute("INSERT INTO tasks (id, project_id, requirement, status) "
                           "VALUES ($1, $2, 'Synthetic', 'completed')", _TASK, project["id"])
        await pool.execute("UPDATE intents SET state = 'tasked', task_id = $2, handled_at = now(), "
                           "handled_via = 'telegram' WHERE id = $1", tasked, _TASK)

        created = await reply(message("建", CHAT_B, quote=QUOTE))
        retried = await reply(message("建", CHAT_B, quote=RETRY))
        refused = await reply(message("驳回", CHAT_B, quote=REJECT))
        explicit_build = await reply(message(f"建 I-{pending}", CHAT_B))
        explicit_reject = await reply(message(f"驳回 I-{rejected}", CHAT_B))
        explicit_missing = await reply(message("驳回 I-99999", CHAT_B))
        assert await pool.fetchval("SELECT state FROM intents WHERE id = $1", pending) == "pending"
        assert await pool.fetchval("SELECT state FROM intents WHERE id = $1", rejected) == "pending"
        assert await pool.fetchval("SELECT task_id FROM intents WHERE id = $1", tasked) == _TASK

        monkeypatch.setattr(settings, "cached", lambda: Config(mode=Mode.ENFORCE))
        monkeypatch.setattr(cost_hold_routing.store, "get", AsyncMock(return_value={
            "id": 9, "state": "pending", "reason": "unanswered", "origin_channel_id": "channel-telegram",
            "chat_id": CHAT_A, "chat_kind": "chat", "chat_group": True, "launch_estimate_usd": 17}))
        held = await cost_hold_routing.route(message("继续 C-9", CHAT_B), platform=object())
        assert held.action is None
        same = intent_routing.CROSS_CHAT_REPLY
        assert created == retried == refused == explicit_build == explicit_reject == explicit_missing == held.reply == same
        assert not any(leak in same for leak in _LEAKS)

        home = await reply(message("驳回", CHAT_A, quote=REJECT))
        assert home == "已驳回意图。" and home != same

    run_db(check, monkeypatch, timeout=40)
