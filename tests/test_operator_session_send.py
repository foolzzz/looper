"""operator_chat.send and an operator session's thread: an archived thread is refused before anything is saved; an
active, an unregistered or another Manager's thread is sent as before; a client token never reaches the registry."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from looper.db import chat, operator_sessions
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401
from tests.test_api_v1_operator_chat_streams import PREFIX, post, prepare, state  # noqa: F401

THREAD = "op-" + "a" * 32


def _registry(monkeypatch, row_state):
    rows = {} if row_state is None else {THREAD: {"thread_id": THREAD, "manager_id": "manager", "state": row_state}}
    read = AsyncMock(side_effect=lambda manager_id, thread_id, **_: rows.get(thread_id))
    monkeypatch.setattr(operator_sessions, "get", read)
    return read


def _send_to(thread, body=None):
    async def run(tmp_path, state):
        async with _serving(tmp_path) as server:
            prepare(server, state)
            return await post(server, "send", {"text": "hello", "session_id": thread, "message_id": "m1", **(body or {})})
    return run


def test_a_message_to_an_archived_thread_is_refused_and_nothing_is_stored(tmp_path, state, monkeypatch):
    read = _registry(monkeypatch, "archived")
    status, _, answer = asyncio.run(_send_to(THREAD)(tmp_path, state))
    assert status == 409 and answer["error"]["code"] == "conflict"
    assert answer["error"]["details"] == {"state": "archived", "reason": "session_archived"}
    assert state.published == []
    chat.save_message.assert_not_awaited()
    read.assert_awaited_once()


@pytest.mark.parametrize("row_state,thread", [("active", THREAD), (None, THREAD), ("archived", "session-web-1")])
def test_an_active_unregistered_or_ordinary_thread_is_sent_as_before(tmp_path, state, monkeypatch, row_state, thread):
    read = _registry(monkeypatch, row_state)
    status, _, answer = asyncio.run(_send_to(thread)(tmp_path, state))
    assert status == 200 and answer["result"]["correlation_id"]
    assert len(state.published) == 1 and state.published[0].payload["channel_context"]["session_id"] == thread
    # Only an op-<32 hex> thread reads the registry: an ordinary dashboard thread adds no read.
    assert read.await_count == (1 if thread == THREAD else 0)


def test_a_client_token_is_refused_before_the_registry_is_read(tmp_path, clients, state, monkeypatch):  # noqa: F811
    read = _registry(monkeypatch, "archived")

    async def run():
        async with _serving(tmp_path) as server:
            prepare(server, state)
            return await _send(server, "POST " + PREFIX + "send", _bearer(CLIENT_TOKEN),
                               '{"text": "hi", "session_id": "' + THREAD + '", "message_id": "m1"}')

    status, _, answer = asyncio.run(run())
    assert status == 403 and answer["error"]["code"] == "forbidden"
    read.assert_not_awaited()
    assert state.published == []
