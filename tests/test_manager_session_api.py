"""The Manager session's profile over HTTP: v1 session get/select_profile, and
``new_session_profile_id`` on POST /api/v1/operator_chat/send. The Manager is a stub, so no database is needed."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, profile_registry
from looper.agents.ops.clients import ClientOps
from looper.agents.http_server import AgentHTTPServer
from looper.agents.message import MANAGER_ADDRESS
from looper.agents.tiers.task import TaskRouter

VIEW = {"session": {"active": True, "runtime": "claude-code", "profile_id": "agent-a"},
        "selected": {"profile_id": "agent-a", "name": "A"}, "effective": {"profile": None, "source": "session"},
        "problem": None, "follow_settings": None, "choices": []}
ORIGIN = {"channel": "web", "chat": None, "sender": "dashboard", "group": False}


class _Writer:
    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        pass


def _manager(**overrides: Any) -> SimpleNamespace:
    result = SimpleNamespace(effect=SimpleNamespace(value="resumes"), text="done")
    return SimpleNamespace(session_view=AsyncMock(return_value=VIEW),
                           select_session_profile=AsyncMock(return_value=result), **overrides)


def _call(method: str, path: str, body: Any, tmp_path: Path, manager: Any = None,
          adapter: Any = None, planner: bool = False) -> tuple[int, Any]:
    router = TaskRouter(runtime_root=tmp_path)
    if planner:
        router.has_planner = lambda task_id: True  # type: ignore[method-assign]
    server = AgentHTTPServer(web_adapter=adapter or SimpleNamespace(), supervisor=SimpleNamespace(),
                             task_router=router, manager=manager)
    writer = _Writer()
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    if path.startswith("/api/v1/"):
        server._client_ops = ClientOps(SimpleNamespace())
        asyncio.run(server._handle_v1(method, path, {}, {}, raw, writer, api_v1.OPERATOR))
    else:
        asyncio.run(server._route_api(method, path, {}, raw, writer))
    head, _, payload = writer.data.partition(b"\r\n\r\n")
    answer = json.loads(payload)
    if path.startswith("/api/v1/") and answer.get("status") == "ok":
        answer = answer["result"]
        api_v1.validate_arguments(api_v1.find(method, path).result, answer)
    return int(head.split()[1]), answer


def test_get_returns_the_view(tmp_path: Path) -> None:
    assert _call("POST", "/api/v1/manager_session/get", b"", tmp_path, _manager()) == (200, VIEW)


def test_put_selects_and_returns_the_effect(tmp_path: Path) -> None:
    manager = _manager()
    status, body = _call("POST", "/api/v1/manager_session/select_profile", {"profile_id": "agent-a"}, tmp_path, manager)
    assert status == 200
    assert body == {**VIEW, "effect": "resumes", "text": "done"}
    manager.select_session_profile.assert_awaited_once_with("agent-a", origin=ORIGIN, via="api",
                                                           input_text="POST /api/v1/manager_session/select_profile")


def test_put_null_follows_the_settings(tmp_path: Path) -> None:
    manager = _manager()
    status, _ = _call("POST", "/api/v1/manager_session/select_profile", {"profile_id": None}, tmp_path, manager)
    assert status == 200
    manager.select_session_profile.assert_awaited_once_with(None, origin=ORIGIN, via="api",
                                                           input_text="POST /api/v1/manager_session/select_profile")


@pytest.mark.parametrize("body", [{}, b"{nope", {"profile_id": 3}])
def test_put_refuses_a_bad_body(tmp_path: Path, body: Any) -> None:
    manager = _manager()
    status, payload = _call("POST", "/api/v1/manager_session/select_profile", body, tmp_path, manager)
    assert status == 400 and payload["error"]
    manager.select_session_profile.assert_not_awaited()


def test_put_refused_selection_is_400(tmp_path: Path) -> None:
    manager = _manager()
    manager.select_session_profile.side_effect = profile_registry.RegistryError("no such profile")
    assert _call("POST", "/api/v1/manager_session/select_profile", {"profile_id": "x"}, tmp_path, manager) == (
        400, {"status": "error", "error": {"code": "invalid", "message": "no such profile"}})


def test_no_manager_is_503(tmp_path: Path) -> None:
    expected = (503, {"status": "error", "error": {"code": "unavailable", "message": "the Manager is not running"}})
    assert _call("POST", "/api/v1/manager_session/get", b"", tmp_path) == expected
    assert _call("POST", "/api/v1/manager_session/select_profile", {"profile_id": None}, tmp_path) == expected


@pytest.mark.parametrize("action,body", [("get", {}), ("select_profile", {"profile_id": None})])
def test_an_explicit_unknown_manager_cannot_fall_back_to_default(tmp_path, action, body):
    manager = _manager()
    status, answer = _call("POST", "/api/v1/manager_session/" + action,
                           {**body, "manager": "manager-other"}, tmp_path, manager)
    assert status == 404 and answer["error"]["code"] == "not_found"
    manager.session_view.assert_not_awaited()
    manager.select_session_profile.assert_not_awaited()


def _send(tmp_path: Path, body: dict[str, Any], monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> tuple[
        int, Any, AsyncMock]:
    adapter = SimpleNamespace(handle_user_message=AsyncMock(return_value={"correlation_id": "c"}))
    monkeypatch.setattr(profile_registry, "check_selection", AsyncMock(return_value=None))
    from looper.agents import projects
    monkeypatch.setattr(projects, "store_chat_supplement", AsyncMock(return_value=None))
    status, payload = _call("POST", "/api/v1/operator_chat/send", body, tmp_path, adapter=adapter, **kwargs)
    return status, payload, adapter.handle_user_message


def test_send_passes_the_profile_with_new(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    status, _, handle = _send(tmp_path, {"text": "/new", "new_session_profile_id": "agent-a"}, monkeypatch)
    assert status == 200
    assert handle.await_args.kwargs["new_session_profile_id"] == "agent-a"
    assert handle.await_args.kwargs["target"] == MANAGER_ADDRESS


def test_send_without_the_profile_passes_nothing_new(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, handle = _send(tmp_path, {"text": "/new"}, monkeypatch)
    assert "new_session_profile_id" not in handle.await_args.kwargs


_TYPED = {"source": "input", "pasted": False, "parts": [{"kind": "typed", "text": "hello"}]}


def test_send_copies_a_typed_composition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    status, _, handle = _send(tmp_path, {"text": "hello", "composition": _TYPED}, monkeypatch)
    assert status == 200
    assert handle.await_args.kwargs["composition"] == _TYPED


def test_send_without_composition_passes_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, handle = _send(tmp_path, {"text": "hello"}, monkeypatch)
    assert "composition" not in handle.await_args.kwargs


def test_send_refuses_a_composition_that_is_not_the_input_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    status, _, handle = _send(tmp_path, {"text": "hello", "composition": {"source": "clipboard", "pasted": True}},
                              monkeypatch)
    assert status == 400
    handle.assert_not_awaited()


def test_send_profile_with_other_text_is_400(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    status, payload, handle = _send(tmp_path, {"text": "hello", "new_session_profile_id": "agent-a"}, monkeypatch)
    assert status == 400 and payload["error"]["message"] == "new_session_profile_id goes only with /new to the Manager"
    handle.assert_not_awaited()


def test_send_profile_to_a_planner_is_400(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"text": "/new", "new_session_profile_id": "agent-a", "target": {"kind": "planner", "task_id": "task-1"}}
    status, payload, handle = _send(tmp_path, body, monkeypatch, planner=True)
    assert status == 400 and "only with /new to the Manager" in payload["error"]["message"]
    handle.assert_not_awaited()


def test_send_refused_profile_is_400(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = SimpleNamespace(handle_user_message=AsyncMock())
    monkeypatch.setattr(profile_registry, "check_selection",
                        AsyncMock(side_effect=profile_registry.RegistryError("cannot serve")))
    status, payload = _call("POST", "/api/v1/operator_chat/send", {"text": "/new", "new_session_profile_id": "x"}, tmp_path,
                            adapter=adapter)
    assert (status, payload) == (400, {"status": "error", "error": {"code": "invalid", "message": "cannot serve"}})
    adapter.handle_user_message.assert_not_awaited()


def test_manager_session_operations_accept_clients() -> None:
    for action in ("get", "select_profile"):
        assert not api_v1.find("POST", "/api/v1/manager_session/" + action).operator_only
