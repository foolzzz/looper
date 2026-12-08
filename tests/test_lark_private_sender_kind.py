"""A private Lark chat records a person when the sender type is missing or unknown.

A group chat still does not treat an unknown sender as a person.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from lark_cli_stand_in import BOT_OPEN_ID, OPEN_ID
from looper.agents.channels import lark_stream
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.lark import LarkChannelAdapter


def _event(sender_type, *, group):
    sender = {"sender_id": {"open_id": OPEN_ID}}
    if sender_type is not None:
        sender["sender_type"] = sender_type
    message = {"chat_id": "oc_group" if group else "oc_dm", "chat_type": "group" if group else "p2p",
               "message_type": "text", "message_id": "om_private", "content": json.dumps({"text": "hello"})}
    if group:
        message["content"] = json.dumps({"text": "@_user_1 hello"})
        message["mentions"] = [{"key": "@_user_1", "name": "HelperBot", "id": {"open_id": BOT_OPEN_ID}}]
    return lark_stream._flat_event(json.dumps({
        "header": {"event_type": lark_stream.RECEIVE_EVENT},
        "event": {"sender": sender, "message": message},
    }).encode())


def _publish(monkeypatch, tmp_path, event):
    adapter = LarkChannelAdapter(runtime_root=tmp_path, bot_open_id=BOT_OPEN_ID,
                                 allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
    publish = AsyncMock()
    adapter._bus = SimpleNamespace(publish=publish)
    monkeypatch.setattr(adapter, "_turned_off", AsyncMock(return_value=False))
    monkeypatch.setattr(adapter, "_sender_name", AsyncMock(return_value="Sender"))
    monkeypatch.setattr(adapter._reactions, "add", lambda *_args: None)

    async def check():
        await adapter._process_lark_event(event)
        return publish.call_args.args[0]

    return check


@pytest.mark.parametrize("sender_type", [None, "unknown"])
def test_private_chat_keeps_a_person_when_sender_type_is_missing_or_unknown(monkeypatch, tmp_path, sender_type):
    message = asyncio.run(_publish(monkeypatch, tmp_path, _event(sender_type, group=False))())
    assert message.payload["channel_context"]["sender_kind"] == "person"
