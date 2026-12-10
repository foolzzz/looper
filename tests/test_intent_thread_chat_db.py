"""A quoted intent command acts only when the quoted message's thread is in this chat.

Telegram numbers message ids per chat, so the same external id can be named from another chat. An explicit
intent id still does not need a matching post.
"""

from __future__ import annotations

from datetime import datetime, timezone

from looper.agents import intent_routing
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType, manager_address
from tests import leads_support as leads
from tests import subscription_support as stream
from tests.db_support import run_db

CHAT_A = "-1002312001"
CHAT_B = "-1002312002"
OPERATOR = "424242"
OTHER = "7"
QUOTE = "om-cross-chat-ref"
HOME = "om-cross-chat-home"
_SUCCESS = ("已驳回意图。", "已建任务并开始。详情请在意图页查看。", "任务已建，已重试启动。详情请在意图页查看。")


def message(text, chat, *, quote=None, sender=OPERATOR):
    context = {"chat_id": chat, "sender_id": sender, "user_id": sender, "sender_kind": "person",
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


def test_one_direct_chat_per_channel_intent_push_makes_external_id_identify_one_thread(monkeypatch):
    async def check(pool):
        await ready(pool)
        owned = await one_intent(pool)
        other = await one_intent(pool)
        await post(pool, owned, QUOTE)
        await post(pool, other, HOME)

        assert await reply(message("驳回", CHAT_B, quote="om-no-such-post")) is None

        forbidden = await reply(message("驳回", CHAT_B, quote=QUOTE, sender=OTHER))
        assert forbidden == intent_routing._FORBIDDEN
        assert await pool.fetchval("SELECT state FROM intents WHERE id = $1", owned) == "pending"

        wrong = await reply(message("驳回", CHAT_B, quote=QUOTE))
        assert wrong is not None and all(line not in wrong for line in _SUCCESS)
        assert QUOTE not in wrong and "I-" not in wrong
        assert await pool.fetchval("SELECT state FROM intents WHERE id = $1", owned) == "pending"

        home = await reply(message("驳回", CHAT_A, quote=QUOTE))
        assert home == "已驳回意图。"
        assert await pool.fetchval("SELECT state FROM intents WHERE id = $1", owned) == "rejected"

        explicit_wrong = await reply(message(f"驳回 I-{other}", CHAT_B))
        assert explicit_wrong == intent_routing.CROSS_CHAT_REPLY
        assert await pool.fetchval("SELECT state FROM intents WHERE id = $1", other) == "pending"

        explicit_home = await reply(message(f"驳回 I-{other}", CHAT_A))
        assert explicit_home == "已驳回意图。"
        assert await pool.fetchval("SELECT state FROM intents WHERE id = $1", other) == "rejected"

    run_db(check, monkeypatch, timeout=40)
