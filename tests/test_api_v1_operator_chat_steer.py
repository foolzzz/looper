"""operator_chat.send delivery: a per-message steer reaches the bus only when it can be honoured."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, chat_settings, chat_targets
from looper.agents.message import MANAGER_ADDRESS
from looper.db import chat
from tests.test_api_v1_operator_chat_streams import PREFIX, post, prepare, state  # noqa: F401
from tests.test_api_v1_auth import _serving


@pytest.fixture
def modes(monkeypatch):
    def apply(*, enabled=False, on_demand=False):
        monkeypatch.setattr(chat_settings, "_mid_turn_input_enabled", enabled)
        monkeypatch.setattr(chat_settings, "_mid_turn_on_demand", on_demand)
    apply()
    return apply


def send(body):
    async def run(tmp_path, state):
        async with _serving(tmp_path) as server:
            prepare(server, state)
            return await post(server, "send", {"text": "hello", "session_id": "thread", "message_id": "m1", **body})
    return run


def test_field_is_in_the_documented_schema():
    operation = api_v1.find("POST", PREFIX + "send")
    assert operation.request["properties"]["delivery"] == {"enum": ["queue", "steer"]}
    assert operation.description.startswith(operation.summary)


@pytest.mark.parametrize("mode", ["on_demand", "all"])
def test_steer_reaches_the_bus_with_the_field(tmp_path, state, modes, mode):
    modes(enabled=mode == "all", on_demand=mode == "on_demand")
    status, _, answer = asyncio.run(send({"delivery": "steer"})(tmp_path, state))
    assert status == 200 and answer["result"]["correlation_id"]
    (envelope,) = state.published
    assert envelope.payload["delivery"] == "steer" and envelope.target == MANAGER_ADDRESS


@pytest.mark.parametrize("body,mode", [({}, "off"), ({}, "on_demand"), ({}, "all"), ({"delivery": "queue"}, "off")])
def test_payload_has_no_delivery_key_unless_steer_is_asked(tmp_path, state, modes, body, mode):
    modes(enabled=mode == "all", on_demand=mode == "on_demand")
    status, _, _ = asyncio.run(send(body)(tmp_path, state))
    assert status == 200
    (envelope,) = state.published
    # Absent field: the payload is exactly what it was before the field existed.
    assert set(envelope.payload) == {"text", "language", "attachments", "channel_context"} | (
        {"delivery"} if body.get("delivery") == "queue" else set())


def test_steer_with_mid_turn_off_is_a_conflict_and_nothing_is_stored(tmp_path, state, modes):
    status, _, answer = asyncio.run(send({"delivery": "steer"})(tmp_path, state))
    assert status == 409 and answer["error"]["code"] == "mid_turn_input_off"
    assert state.published == []
    chat.save_message.assert_not_awaited()


@pytest.mark.parametrize("body", [
    {"target": {"kind": "manager", "id": "manager-other"}},
    {"target": {"kind": "planner", "task_id": "running"}},
])
def test_steer_works_for_specialist_managers_and_planners_when_enabled(tmp_path, state, modes, monkeypatch, body):
    from looper.agents import projects

    modes(on_demand=True)
    monkeypatch.setattr(chat_targets.db_managers, "get_manager", AsyncMock(return_value={"deleted_at": None}))
    async def _fake_supplement(task_id, text, *, wake=None, **_kwargs):
        return await wake(1)
    monkeypatch.setattr(projects, "add_task_supplement", _fake_supplement)
    status, _, answer = asyncio.run(send({"delivery": "steer", **body})(tmp_path, state))
    assert status == 200 and answer["result"]["correlation_id"]
    (envelope,) = state.published
    assert envelope.payload["delivery"] == "steer"


@pytest.mark.parametrize("body", [
    {"target": {"kind": "manager", "id": "manager-other"}},
    {"target": {"kind": "planner", "task_id": "running"}},
])
def test_steer_conflicts_for_specialist_managers_and_planners_when_off(tmp_path, state, modes, monkeypatch, body):
    monkeypatch.setattr(chat_targets.db_managers, "get_manager", AsyncMock(return_value={"deleted_at": None}))
    status, _, answer = asyncio.run(send({"delivery": "steer", **body})(tmp_path, state))
    assert status == 409 and answer["error"]["code"] == "mid_turn_input_off"
    assert state.published == []
    chat.save_message.assert_not_awaited()


def test_steer_is_invalid_with_attachments(tmp_path, state, modes):
    modes(on_demand=True)
    status, _, answer = asyncio.run(
        send({"delivery": "steer", "attachments": [{"filename": "a.txt", "content_base64": "eA=="}]})(tmp_path, state)
    )
    assert status == 400 and answer["error"]["code"] == "invalid" and answer["error"]["field"] == "delivery"
    assert state.published == []
    chat.save_message.assert_not_awaited()


def test_unknown_delivery_value_is_rejected(tmp_path, state, modes):
    modes(on_demand=True)
    status, _, answer = asyncio.run(send({"delivery": "now"})(tmp_path, state))
    assert status == 400 and state.published == []
