"""Unit tests for Wave 18: 5-role delegation, ACP prefix unwrapping, Playbook bridge,
and peer Digital Employee archive / reassign-delete lifecycle."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, employee_collab, managers_api
from looper.agents.message import MessageEnvelope, MessageType, channel_address, manager_address
from looper.agents.ops import Call, ErrorCode, OpError, Turn
from looper.agents.ops import delegate as ops_delegate
from looper.agents.ops.service import MANAGER_TOOLS, ManagerOps, Platform
from looper.agents.tiers import manager as manager_tier
from looper.agents.tiers.planner import PlannerAgent, TaskPlan


# --- 1. ACP direct MCP tool prefix unwrapping ---


@pytest.mark.parametrize(
    "raw_name,expected",
    [
        ("mcp__looper__looper_task_create", "looper_task_create"),
        ("looper__looper_task_create", "looper_task_create"),
        ("mcp:looper:looper_task_create", "looper_task_create"),
        ("looper:looper_task_create", "looper_task_create"),
        ("looper/looper_task_create", "looper_task_create"),
        ("looper.looper_task_create", "looper_task_create"),
    ],
)
def test_looper_call_unwraps_direct_acp_prefixes(raw_name: str, expected: str) -> None:
    unwrapped = manager_tier._looper_call(raw_name, {"project": "alpha"})
    assert unwrapped == (expected, {"project": "alpha"})


def test_looper_call_unwraps_call_mcp_tool_with_direct_prefix() -> None:
    unwrapped = manager_tier._looper_call(
        "call_mcp_tool",
        {
            "ServerName": "looper",
            "ToolName": "looper:looper_delegate",
            "Arguments": '{"to_manager_id": "manager-core"}',
        },
    )
    assert unwrapped == ("looper_delegate", {"to_manager_id": "manager-core"})


# --- 2. Static MANAGER_TOOLS unchanged + dynamic _with_delegate_tool mounting ---


def test_static_manager_tools_unchanged() -> None:
    assert ops_delegate.TOOL_NAME not in {tool.name for tool in MANAGER_TOOLS}


def test_with_delegate_tool_mounts_only_when_non_archived_peer_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"id": "manager", "name": "Digital Employee", "enabled": True},
        {"id": "manager-core", "name": "Core Lead", "enabled": True, "task_scope": "all"},
        {"id": "manager-retired", "name": "Retired", "enabled": False, "task_scope": "own"},
    ]
    monkeypatch.setattr("looper.db.managers.list_managers", AsyncMock(return_value=rows))
    monkeypatch.setattr(
        "looper.db.system_settings.get_settings",
        AsyncMock(return_value={ops_delegate.SETTING_KEY: "true"}),
    )
    monkeypatch.setattr("looper.agents.ops.delegate.list_archived_manager_ids", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr("looper.db.workflows.list_workflows", AsyncMock(return_value=[]))
    monkeypatch.setattr("looper.db.ledger.enabled", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.failures.typing_mode", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr("looper.agents.ops.service.leads_tool", AsyncMock(return_value=None))
    monkeypatch.setattr("looper.agents.ops.service.manager_vault", AsyncMock(return_value=None))
    monkeypatch.setattr("looper.agents.ops.service.session_search_on", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.ops.service.reminders_on", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.ops.service.intents_recognize.enabled", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.ops.service.attention_ack_tools.enabled", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.ops.service.skill_proposal_tools.enabled", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.ops.service.memory_tools.memory_tool", AsyncMock(return_value=None))

    async def _check() -> None:
        ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:8767")
        scope = await ops.current_scope()
        assert ops_delegate.TOOL_NAME in scope.tools

        # If the only peer is archived, looper_delegate unmounts cleanly.
        monkeypatch.setattr(
            "looper.agents.ops.delegate.list_archived_manager_ids",
            AsyncMock(return_value=frozenset({"manager-core"})),
        )
        scope_archived = await ops.current_scope()
        assert ops_delegate.TOOL_NAME not in scope_archived.tools

    asyncio.run(_check())


# --- 3. looper_delegate tool execution, anti-loop & receipt block ---


def test_delegate_persists_handoff_publishes_envelope_and_adds_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    published: list[MessageEnvelope] = []

    class _FakeBus:
        async def publish(self, env: MessageEnvelope) -> None:
            published.append(env)

    monkeypatch.setattr("looper.agents.ops.service.operator_call", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "looper.db.managers.get_manager",
        AsyncMock(
            return_value={
                "id": "manager-core",
                "name": "Core Lead",
                "enabled": True,
                "tools": "all",
                "task_scope": "all",
            }
        ),
    )
    monkeypatch.setattr("looper.agents.ops.delegate.list_archived_manager_ids", AsyncMock(return_value=frozenset()))
    send_mock = AsyncMock(
        return_value={
            "request": {"collab_id": "col-abcdef123456"},
            "wakes_target": True,
            "effective_capabilities": ["tasks", "projects", "schedules"],
        }
    )
    monkeypatch.setattr(employee_collab, "send_collab_request", send_mock)

    origin = replace(
        MessageEnvelope.create(
            source=channel_address("web"),
            target=manager_address("manager"),
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "Fix timeout in api", "channel_context": {"session_id": "web-s1"}},
            metadata={"origin_channel_id": "channel-web"},
        ),
        message_id="msg-1",
    )
    turn = Turn(channel="web", chat="web-s1", message_id="msg-1", envelope=origin)
    scope = SimpleNamespace(manager_id="manager")
    fleet = SimpleNamespace(get=lambda mid: object() if mid == "manager-core" else None)
    call = Call(
        arguments={
            "to_manager_id": "manager-core",
            "subject": "Fix API timeout",
            "brief": "Investigate recent timeout alerts and fix the root cause.",
        },
        turn=turn,
        platform=Platform(bus=_FakeBus(), task_router=None, managers=fleet),
        scope=scope,
    )

    result = asyncio.run(ops_delegate._run(call))
    assert result["collab_id"] == "col-abcdef123456"
    assert result["status"] == "delegated"
    assert len(published) == 1
    dispatched = published[0]
    assert dispatched.target == manager_address("manager-core")
    assert dispatched.message_id == "delegated-col-abcdef123456"
    assert dispatched.metadata["delegated_handoff"]["collab_id"] == "col-abcdef123456"
    assert dispatched.payload["channel_context"] == {"session_id": "web-s1"}
    assert turn.blocks == ["⚡ 已转交 Core Lead（manager-core）跟进：Fix API timeout（协作单 #col-abcdef123456）"]


def test_delegate_refuses_second_hop_and_peer_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("looper.agents.ops.service.operator_call", AsyncMock(return_value=True))
    origin = MessageEnvelope.create(
        source=channel_address("web"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "x"},
        metadata={"delegated_handoff": {"collab_id": "col-1"}},
    )
    turn = Turn(channel="web", chat="c1", message_id="m1", envelope=origin)
    call = Call(
        arguments={"to_manager_id": "manager-core", "subject": "Loop", "brief": "No loop"},
        turn=turn,
        platform=Platform(bus=object(), task_router=None),
        scope=SimpleNamespace(manager_id="manager"),
    )
    with pytest.raises(OpError) as exc_info:
        asyncio.run(ops_delegate._run(call))
    assert exc_info.value.code is ErrorCode.FORBIDDEN

    plain_turn = Turn(channel="web", chat="c1", message_id="m2")
    peer_call = Call(
        arguments={"to_manager_id": "manager-other", "subject": "Hop", "brief": "No hop"},
        turn=plain_turn,
        platform=Platform(bus=object(), task_router=None),
        scope=SimpleNamespace(manager_id="manager-core"),
    )
    with pytest.raises(OpError) as exc_peer:
        asyncio.run(ops_delegate._run(peer_call))
    assert exc_peer.value.code is ErrorCode.FORBIDDEN


# --- 4. Silent background delegation turn vs clarification follow-up ---


def test_delegated_handoff_skips_user_persist_and_status_noise() -> None:
    env = MessageEnvelope.create(
        source=channel_address("web"),
        target=manager_address("manager-core"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "[DELEGATED HANDOFF #col-1]"},
        metadata={"delegated_handoff": {"collab_id": "col-1", "from_manager_id": "manager"}},
    )
    agent = object.__new__(manager_tier.ManagerAgent)
    agent._coalesced_children = {}
    agent._persisted = set()
    agent._persist_chat = AsyncMock()
    agent._bus = SimpleNamespace(publish=AsyncMock())

    asyncio.run(agent._persist_user(env, env.payload["text"]))
    asyncio.run(agent._send_turn_started(env, can_stop=True, can_steer=False))
    asyncio.run(agent._send_status(env, "thinking", phase=True))

    agent._persist_chat.assert_not_awaited()
    agent._bus.publish.assert_not_awaited()


# --- 5. PlannerAgent Playbook-to-Planner bridge ---


def test_planner_loads_domain_playbooks_and_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    planner = object.__new__(PlannerAgent)
    planner._task_id = "task-pb-1"

    monkeypatch.setattr(
        "looper.db.tasks.get_task",
        AsyncMock(return_value={"id": "task-pb-1", "manager_id": "manager-core"}),
    )
    monkeypatch.setattr(
        "looper.db.digital_employee_autonomy.list_playbooks",
        AsyncMock(
            return_value=[
                {
                    "playbook_id": "pb-1",
                    "manager_id": "manager-core",
                    "slug": "latency-triage",
                    "title": "API Latency Triage",
                    "trigger_keywords": ["timeout", "latency"],
                    "sop_markdown": "1. Check p99 latency metrics.\n2. Inspect slow queries.",
                    "enabled": True,
                }
            ]
        ),
    )

    plan = TaskPlan(
        plan_id="p1",
        goal_id="g1",
        requirement="Fix API timeout spike on checkout",
        work_dir="/tmp/repo",
        project_name="core-api",
    )
    rendered = asyncio.run(planner._load_domain_playbooks(plan))
    assert "## Domain Playbooks (manager-core)" in rendered
    assert "API Latency Triage" in rendered

    monkeypatch.setattr("looper.db.tasks.get_task", AsyncMock(side_effect=RuntimeError("db down")))
    assert asyncio.run(planner._load_domain_playbooks(plan)) == ""


# --- 6. Peer Digital Employee archive & reassign-delete API validation ---


def test_managers_v1_schema_accepts_archived_and_reassign_dependents() -> None:
    update_op = api_v1.find("POST", "/api/v1/managers/update")
    api_v1.validate_arguments(update_op.request, {"manager_id": "manager-old", "fields": {"archived": True}})
    api_v1.validate_arguments(update_op.request, {"manager_id": "manager-old", "fields": {"archived": False}})

    delete_op = api_v1.find("POST", "/api/v1/managers/delete")
    api_v1.validate_arguments(delete_op.request, {"manager_id": "manager-old"})
    api_v1.validate_arguments(delete_op.request, {"manager_id": "manager-old", "reassign_dependents": True})

    create_op = api_v1.find("POST", "/api/v1/managers/create")
    with pytest.raises(OpError):
        api_v1.validate_arguments(
            create_op.request,
            {"key": "bad", "name": "Bad", "system_prompt": "x", "archived": True},
        )


def test_delete_manager_reassign_dependents_refuses_enabled_and_allows_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "looper.db.managers.get_manager",
        AsyncMock(return_value={"id": "manager-old", "name": "Old Lead", "enabled": True}),
    )
    with pytest.raises(managers_api.RequestError) as exc_enabled:
        asyncio.run(managers_api.delete_manager("manager-old", reassign_dependents=True))
    assert exc_enabled.value.status == managers_api.HTTP_409
    assert "disable it before deleting" in str(exc_enabled.value)

    monkeypatch.setattr(
        "looper.db.managers.get_manager",
        AsyncMock(return_value={"id": "manager-old", "name": "Old Lead", "enabled": False}),
    )
    db_delete = AsyncMock(return_value="deleted")
    monkeypatch.setattr("looper.db.managers.delete_manager", db_delete)
    monkeypatch.setattr(managers_api, "managers_view", AsyncMock(return_value={"managers": [], "max_enabled": 8}))
    monkeypatch.setattr(managers_api, "_on_change", AsyncMock())

    out = asyncio.run(managers_api.delete_manager("manager-old", reassign_dependents=True))
    assert out == {"managers": [], "max_enabled": 8}
    db_delete.assert_awaited_once_with("manager-old", reassign_dependents=True)


def test_manager_view_clears_archived_when_enabled_or_builtin() -> None:
    base = {
        "id": "manager-a",
        "name": "Alpha",
        "description": "",
        "system_prompt": "p",
        "profile_id": None,
        "tools": "tasks",
        "task_scope": "own",
        "task_policy": "free",
        "enabled": False,
        "revision": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    assert managers_api.manager_view(base, [], archived=True)["archived"] is True
    assert managers_api.manager_view({**base, "enabled": True}, [], archived=True)["archived"] is False
    assert managers_api.manager_view({**base, "id": "manager"}, [], archived=True)["archived"] is False


def test_delegate_tool_stays_off_by_default_until_setting_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops_delegate, "has_enabled_domain_leaders", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "looper.db.system_settings.get_settings",
        AsyncMock(return_value={}),
    )
    assert asyncio.run(ops_delegate.enabled()) is False

    monkeypatch.setattr(
        "looper.db.system_settings.get_settings",
        AsyncMock(return_value={ops_delegate.SETTING_KEY: "true"}),
    )
    assert asyncio.run(ops_delegate.enabled()) is True

    monkeypatch.setattr(ops_delegate, "has_enabled_domain_leaders", AsyncMock(return_value=False))
    assert asyncio.run(ops_delegate.enabled()) is False
