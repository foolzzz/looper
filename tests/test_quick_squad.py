"""Quick Squad & 3-field custom agent launch, presets, profile listing, mobile auth and AgentRoom directive tests."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, mobile_auth, profile_registry, projects, quick_squad, room
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, OpError
from looper.agents.ops.clients import ClientOps
from looper.agents.task_roles import RoleForbidden
from looper.db import projects as db_projects, room as db_room, steps as db_steps, system_settings as db_settings, tasks as db_tasks
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401
from tests.test_operator_auth import TOKEN


@pytest.fixture
def fake_settings(monkeypatch):
    stored: dict[str, str] = {}

    async def read(keys):
        return {k: stored[k] for k in keys if k in stored}

    async def write(values):
        for k, v in values.items():
            if v is None:
                stored.pop(k, None)
            else:
                stored[k] = v

    monkeypatch.setattr(db_settings, "get_settings", read)
    monkeypatch.setattr(db_settings, "put_settings", write)
    return stored


def test_quick_squad_operations_and_mobile_read_only_boundaries():
    for op_id in (
        "quick_squad.launch",
        "quick_squad.presets_list",
        "quick_squad.presets_save",
        "quick_squad.presets_delete",
        "tasks.room_post",
    ):
        op = api_v1.find("POST", "/api/v1/" + op_id.replace(".", "/"))
        assert op is not None, op_id
        assert op.operator_only is True
        assert op.level is ActionLevel.INSIDE

    profiles_list = api_v1.find("POST", "/api/v1/profiles/list")
    assert profiles_list is not None
    assert profiles_list.risk == "read"
    assert profiles_list.level is ActionLevel.INSIDE

    # Mutating operations are denied to read-only paired mobile devices.
    for denied in ("quick_squad.launch", "quick_squad.presets_save", "quick_squad.presets_delete", "tasks.room_post"):
        op = api_v1.find("POST", "/api/v1/" + denied.replace(".", "/"))
        assert mobile_auth.is_read_only_allowed(op) is False

    # Read-only listing endpoints stay permitted for read-only devices.
    for allowed in ("quick_squad.presets_list", "profiles.list"):
        op = api_v1.find("POST", "/api/v1/" + allowed.replace(".", "/"))
        assert mobile_auth.is_read_only_allowed(op) is True


def test_builtin_presets_obey_rfc0001_no_hardcoded_profiles(fake_settings):
    presets = asyncio.run(quick_squad.list_presets())
    assert len(presets) >= 2
    for preset in presets:
        assert preset["builtin"] is True
        assert 1 <= len(preset["members"]) <= quick_squad.MAX_MEMBERS
        for member in preset["members"]:
            assert member["profile_id"] is None


@pytest.mark.parametrize("bad_members,expected_match", [
    ([], "between 1 and 6"),
    (
        [{"name": f"agent_{i}", "kind": "work", "instructions": "do work"} for i in range(7)],
        "between 1 and 6",
    ),
    (
        [{"name": "worker", "kind": "work", "instructions": "reserved"}],
        "conflicts with a built-in role",
    ),
    (
        [{"name": "Reviewer", "kind": "review", "instructions": "reserved"}],
        "conflicts with a built-in role",
    ),
    (
        [
            {"name": "frontend", "kind": "work", "instructions": "ui"},
            {"name": "Frontend", "kind": "review", "instructions": "dup"},
        ],
        "duplicate member name",
    ),
    (
        [{"name": "builder", "kind": "admin", "instructions": "invalid kind"}],
        "kind must be one of",
    ),
    (
        [{"name": "builder", "kind": "work", "instructions": "   "}],
        "role_prompt is required",
    ),
])
def test_normalize_members_rejects_invalid_definitions(bad_members, expected_match):
    with pytest.raises(OpError) as exc_info:
        asyncio.run(quick_squad.normalize_members(bad_members, project_id=None))
    assert exc_info.value.code is ErrorCode.INVALID
    assert expected_match in str(exc_info.value)


def test_normalize_members_validates_profile_dynamically_and_derives_cjk_role_keys(monkeypatch):
    seen_checks: list[tuple[str | None, str, str]] = []

    async def fake_allowed(project_id, wanted, kind):
        seen_checks.append((project_id, wanted, kind.value))
        if wanted == "profile-blocked":
            raise RoleForbidden("not on the project's list")
        return {"id": wanted, "name": wanted}

    monkeypatch.setattr(quick_squad, "allowed_profile", fake_allowed)

    members = asyncio.run(quick_squad.normalize_members([
        {"name": "安全审计专家", "kind": "review", "profile_id": "profile-custom-1", "instructions": "检查鉴权与越权风险"},
        {"name": "backend_dev", "kind": "work", "profile_id": None, "instructions": "实现后端 API 与单测"},
    ], project_id="proj-1"))

    assert members[0].role_key == "review-1"
    assert members[0].profile_id == "profile-custom-1"
    assert members[1].role_key == "backend_dev"
    assert members[1].profile_id is None
    assert seen_checks == [("proj-1", "profile-custom-1", "review")]

    with pytest.raises(OpError) as exc_info:
        asyncio.run(quick_squad.normalize_members([
            {"name": "coder", "kind": "work", "profile_id": "profile-blocked", "instructions": "code"},
        ], project_id="proj-1"))
    assert exc_info.value.code is ErrorCode.INVALID
    assert "not on the project's list" in str(exc_info.value)


def test_launch_single_3field_agent_and_multi_member_squad_with_preset(monkeypatch, fake_settings):
    captured: list[dict] = []

    monkeypatch.setattr(db_projects, "get_project", AsyncMock(return_value={
        "id": "proj-1",
        "name": "Demo",
        "work_dir": "/tmp/demo",
    }))
    monkeypatch.setattr(
        quick_squad,
        "allowed_profile",
        AsyncMock(side_effect=lambda project_id, wanted, kind: {"id": wanted, "name": wanted}),
    )
    monkeypatch.setattr(profile_registry, "check_selection", AsyncMock(return_value=None))

    async def fake_create_task_core(data, *, roles=(), template_name=None, task_fields=None, **_kwargs):
        captured.append({"data": data, "roles": list(roles), "template_name": template_name, "task_fields": task_fields})
        return {
            "task_id": f"task-{len(captured)}",
            "status": "init",
            "created_at": "2026-12-15T00:00:00Z",
            "project_id": data["project_id"],
        }

    monkeypatch.setattr(projects, "create_task_core", fake_create_task_core)

    # 1) Single 3-field ad-hoc custom agent (Name + Profile + Prompt)
    single = asyncio.run(quick_squad.launch_squad(
        project_id="proj-1",
        title="修复支付幂等性",
        goal="定位并修复重复回调导致的状态覆盖问题",
        members=[{
            "name": "payment_specialist",
            "kind": "work",
            "profile_id": "profile-high-reasoning",
            "instructions": "优先补齐表驱动单测，确保幂等键检查具备原子性。",
        }],
    ))
    assert single["task_id"] == "task-1"
    assert single["saved_preset"] is None
    assert single["members"] == [{
        "role_key": "payment_specialist",
        "name": "payment_specialist",
        "kind": "work",
        "profile_id": "profile-high-reasoning",
    }]
    assert captured[0]["template_name"] == "quick_squad"
    assert "## Quick Squad Roster" in captured[0]["data"]["requirement"]
    assert captured[0]["roles"][0]["profile_id"] == "profile-high-reasoning"

    # 2) Multi-member squad with preset persistence
    squad = asyncio.run(quick_squad.launch_squad(
        project_id="proj-1",
        title="新功能端到端交付",
        goal="完成前后端联调与安全评审",
        members=[
            {"name": "前端专家", "kind": "work", "profile_id": "profile-a", "instructions": "实现交互与 Vitest"},
            {"name": "安全评审", "kind": "review", "profile_id": "profile-b", "instructions": "审计 XSS 与权限边界"},
        ],
        save_preset_name="前端+安全小队",
    ))
    assert squad["task_id"] == "task-2"
    assert squad["saved_preset"] is not None
    assert squad["saved_preset"]["name"] == "前端+安全小队"
    assert [m["role_key"] for m in squad["members"]] == ["work-1", "review-2"]
    assert len(captured[1]["roles"]) == 2
    assert "Attach the defined review role(s)" in captured[1]["data"]["requirement"]

    # Saved preset is returned by presets_list
    listed = asyncio.run(quick_squad.list_presets())
    custom_names = [p["name"] for p in listed if not p["builtin"]]
    assert custom_names == ["前端+安全小队"]


def test_presets_save_update_delete_and_builtin_protection(monkeypatch, fake_settings):
    monkeypatch.setattr(profile_registry, "check_selection", AsyncMock(return_value=None))

    saved = asyncio.run(quick_squad.save_preset(
        name="我的小队",
        description="常用开发组合",
        members=[{"name": "dev_a", "kind": "work", "profile_id": "prof-1", "instructions": "写代码"}],
    ))
    preset_id = saved["preset"]["id"]
    assert saved["preset"]["builtin"] is False

    # Saving with same name updates in-place keeping the same id
    updated = asyncio.run(quick_squad.save_preset(
        name="我的小队",
        description="更新说明",
        members=[
            {"name": "dev_a", "kind": "work", "profile_id": "prof-1", "instructions": "写代码"},
            {"name": "rev_a", "kind": "review", "profile_id": None, "instructions": "做评审"},
        ],
    ))
    assert updated["preset"]["id"] == preset_id
    assert len(updated["preset"]["members"]) == 2

    # Cannot overwrite built-in template name
    with pytest.raises(OpError) as exc_info:
        asyncio.run(quick_squad.save_preset(
            name="全栈双人组",
            members=[{"name": "dev_a", "kind": "work", "instructions": "x"}],
        ))
    assert exc_info.value.code is ErrorCode.INVALID

    # Cannot delete built-in template
    with pytest.raises(OpError) as exc_info:
        asyncio.run(quick_squad.delete_preset("builtin-fullstack-duo"))
    assert exc_info.value.code is ErrorCode.FORBIDDEN

    # Delete custom preset succeeds
    deleted = asyncio.run(quick_squad.delete_preset(preset_id))
    assert deleted["deleted"] == preset_id
    assert all(p["id"] != preset_id for p in deleted["presets"])

    # Deleting missing preset returns NOT_FOUND
    with pytest.raises(OpError) as exc_info:
        asyncio.run(quick_squad.delete_preset("preset-missing"))
    assert exc_info.value.code is ErrorCode.NOT_FOUND


@pytest.mark.usefixtures("clients")
def test_http_v1_quick_squad_profiles_list_and_client_rejection(tmp_path, monkeypatch, fake_settings):
    monkeypatch.setattr(profile_registry, "registry_view", AsyncMock(return_value={
        "profiles": [{
            "profile_id": "agent-custom-1",
            "name": "Custom Profile 1",
            "runtime_id": "rt-test",
            "runtime": "claude-code",
            "provider": {"provider_id": "prov-1", "name": "Provider 1", "kind": "anthropic"},
            "model_id": "m-1",
            "model": {"model_id": "m-1", "name": "Configured Model", "upstream_id": "configured-model"},
            "effort": None,
            "agent_teams": False,
            "web_search": False,
            "model_path": {"kind": "direct"},
            "custom_prompt": "",
            "roles": ["worker", "reviewer"],
            "builtin": False,
            "used_by": None,
            "fallback_profile_id": None,
            "fallback_profile_name": None,
        }],
    }))
    monkeypatch.setattr(profile_registry, "check_selection", AsyncMock(return_value=None))

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())

            # Client token cannot invoke operator-only quick_squad endpoints
            status, _, err = await _send(server, "POST /api/v1/quick_squad/presets_list", _bearer(CLIENT_TOKEN), "{}")
            assert status == 403 and err["error"]["code"] == "forbidden"

            # Operator can list profiles dynamically
            status, _, body = await _send(server, "POST /api/v1/profiles/list", _bearer(TOKEN), "{}")
            assert status == 200, body
            assert [p["profile_id"] for p in body["result"]["profiles"]] == ["agent-custom-1"]

            # Operator can list, save, and delete Quick Squad presets via HTTP v1
            status, _, listed = await _send(server, "POST /api/v1/quick_squad/presets_list", _bearer(TOKEN), "{}")
            assert status == 200 and len(listed["result"]["presets"]) >= 2

            save_payload = json.dumps({
                "name": "HTTP Squad",
                "members": [{"name": "coder", "kind": "work", "profile_id": "agent-custom-1", "instructions": "build"}],
            })
            status, _, saved = await _send(server, "POST /api/v1/quick_squad/presets_save", _bearer(TOKEN), save_payload)
            assert status == 200, saved
            pid = saved["result"]["preset"]["id"]

            status, _, deleted = await _send(
                server, "POST /api/v1/quick_squad/presets_delete", _bearer(TOKEN), json.dumps({"id": pid})
            )
            assert status == 200 and deleted["result"]["deleted"] == pid

    asyncio.run(check())


def test_operator_room_post_broadcast_and_targeted_delivery(monkeypatch):
    stored_rows: list[dict] = []
    reminded: list[str] = []
    woken_planners: list[str] = []

    monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value={
        "id": "task-room-1",
        "project_id": "proj-1",
        "status": "running",
    }))
    monkeypatch.setattr(db_projects, "get_project", AsyncMock(return_value={
        "id": "proj-1",
        "agent_room": "on",
    }))
    monkeypatch.setattr(db_steps, "list_steps", AsyncMock(return_value=[
        {"id": "step-1", "step_key": "s1", "status": "running", "role_key": "frontend_dev", "worker_id": "worker-1"},
    ]))
    monkeypatch.setattr(db_room, "consults", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_room, "count", AsyncMock(return_value=0))

    class _Tx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(db_room, "task_transaction", lambda _task_id: _Tx())

    async def fake_add(task_id, **kwargs):
        row = {
            "id": len(stored_rows) + 1,
            "task_id": task_id,
            "sender_seat": kwargs["sender_seat"],
            "sender_kind": kwargs["sender_kind"],
            "kind": kwargs["kind"],
            "body": kwargs["body"],
            "audience": list(kwargs.get("audience") or []),
            "audience_all": bool(kwargs.get("audience_all", False)),
            "via": kwargs.get("via", "agent"),
            "cc_planner": bool(kwargs.get("cc_planner", False)),
            "planner_pending": bool(kwargs.get("planner_pending", False)),
            "refs": [],
            "created_at": None,
        }
        stored_rows.append(row)
        return row

    monkeypatch.setattr(db_room, "add", fake_add)

    from datetime import datetime, timezone

    class _FakePool:
        def room_runs(self, _task_id):
            return {"worker-1": ("running", datetime.now(timezone.utc))}

        async def remind(self, run_id):
            reminded.append(run_id)

    service = room.RoomService(worker_pool=_FakePool())
    monkeypatch.setattr(service, "_wake_planner", lambda tid: woken_planners.append(tid))

    broadcast = asyncio.run(service.operator_post("task-room-1", body="请先对齐接口字段", to=["all"], kind="announce"))
    assert broadcast["id"] == 1
    assert broadcast["message"]["from"] == "operator"
    assert broadcast["message"]["to"] == "all"
    assert reminded == ["worker-1"]
    assert woken_planners == ["task-room-1"]

    targeted = asyncio.run(service.operator_post("task-room-1", body="补充错误码单测", to=["frontend_dev"], kind="info"))
    assert targeted["id"] == 2
    assert targeted["message"]["to"] == ["frontend_dev"]
    assert reminded == ["worker-1", "worker-1"]
    assert woken_planners == ["task-room-1"]  # only planner/all wakes planner
