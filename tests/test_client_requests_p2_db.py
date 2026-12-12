"""P2 of operator-confirmed API client requests, on a real PostgreSQL over HTTP ``/api/v1``:
marked operations store pending requests without applying, strictly operator-only and NEVER operations stay 403,
operator confirmation applies once as the client (decline rejects cleanly), and pending requests surface in
``attention.summary`` and disappear once confirmed, declined, expired or revoked.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper import loopercli
from looper.agents import (agent_settings, api_v1, attention, idle_checks, knowledge, managers_api,
                           project_skills)
from looper.agents.bus import MessageBus
from looper.agents.message import channel_address
from looper.agents.ops import client_policy
from looper.agents.ops.clients import ClientOps
from looper.agents.ops.service import Platform
from looper.agents.tiers.task import TaskRouter
from looper.db import (api_clients, client_requests as db_requests, profile_registry as db_profiles,
                       project_documents, projects, role_configs, task_changes, tasks)
from tests.db_support import DSN, run_db
from tests.test_api_v1_auth import _bearer, _send, _serving
from tests.test_operator_auth import TOKEN
from tests.test_task_agents_db import _profiles

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


@asynccontextmanager
async def _api(tmp_path: Any, pool: Any, *, client_name: str = "partner-agent"):
    view, token = await api_clients.create(client_name, pool=pool)
    async with _serving(tmp_path) as server:
        bus = MessageBus(runtime_root=tmp_path)
        server._supervisor = SimpleNamespace(bus=bus)
        server._web_adapter = SimpleNamespace(_address=channel_address("web"))
        server._task_router = TaskRouter(runtime_root=tmp_path)
        server._worker_pool = SimpleNamespace(recheck=AsyncMock())
        server._client_ops = ClientOps(Platform(bus=bus, task_router=server._task_router,
                                                worker_pool=server._worker_pool, runtime_root=tmp_path))
        paths = {op.operation_id: op.path for op in api_v1.operations()}

        async def call(operation: str, body: dict[str, Any] | None = None, *, client: bool = False,
                       session: str = "p2"):
            status, _, answer = await _send(
                server, f"POST {paths[operation]}",
                {**_bearer(token if client else TOKEN), "X-Looper-Session": session},
                json.dumps(body or {}),
            )
            return status, answer

        async def operator_confirm(request_id: str, *, session: str = "op-confirm") -> tuple[int, dict[str, Any]]:
            status, pending = await call("client_requests.confirm", {"request_id": request_id}, session=session)
            assert status == 202 and pending["status"] == "needs_confirmation", pending
            return await call("confirm", {"confirmation_id": pending["confirmation_id"]}, session=session)

        yield server, call, operator_confirm, view
        await bus.shutdown()


async def _seed_role(pool: Any, role: str = "worker") -> None:
    await pool.execute(
        "INSERT INTO role_configs (role, system_prompt, max_turns, timeout_seconds, enabled) "
        "VALUES ($1, 'Original role prompt.', 30, 300, true) "
        "ON CONFLICT (role) DO UPDATE SET system_prompt = 'Original role prompt.'",
        role,
    )


def test_marked_domain_and_tool_operations_wait_for_operator_and_apply_once(tmp_path: Any,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    async def run(pool: Any) -> None:
        await _profiles(pool)
        await _seed_role(pool, "worker")
        project = await projects.create_project(name="Demo", work_dir=str(tmp_path / "demo"), background="Old bg",
                                                pool=pool)
        await tasks.create_task(task_id="task-1", requirement="Initial requirement", project_id=project["id"],
                                work_dir=str(tmp_path / "demo"), status="init", pool=pool)
        profile_id = await pool.fetchval("SELECT id FROM agent_profiles WHERE NOT builtin LIMIT 1")
        if profile_id is None:
            builtin_runtime = await pool.fetchval("SELECT id FROM runtime_types LIMIT 1")
            builtin_model = await pool.fetchval("SELECT id FROM llm_models LIMIT 1")
            created = await db_profiles.create_profile(
                name="Custom", runtime_id=builtin_runtime, model_id=builtin_model, custom_prompt="Old prompt")
            profile_id = created["id"]
        else:
            await pool.execute("UPDATE agent_profiles SET custom_prompt = 'Old prompt' WHERE id = $1", profile_id)

        async with _api(tmp_path, pool) as (server, call, operator_confirm, client):
            # 1. project_knowledge.add -> pending_operator -> confirm applies once
            status, pending = await call("project_knowledge.add", {
                "project_id": project["id"],
                "document": {"title": "Architecture", "summary": "System notes", "source_kind": "text",
                             "content": "Line one\nLine two"},
            }, client=True)
            assert status == 202 and pending["status"] == "pending_operator", pending
            req_id = pending["request_id"]
            assert await project_documents.list_documents(project["id"]) == []
            status, applied = await operator_confirm(req_id)
            assert status == 200 and applied["result"]["state"] == "applied", applied
            docs = await project_documents.list_documents(project["id"])
            assert len(docs) == 1 and docs[0]["title"] == "Architecture"
            # Cannot apply a second time.
            status, again = await call("client_requests.confirm", {"request_id": req_id})
            assert status == 409 and again["error"]["code"] == "conflict", again
            # Client reads applied outcome via status.
            status, client_status = await call("client_requests.status", {"request_id": req_id}, client=True)
            assert status == 200 and client_status["result"]["state"] == "applied", client_status

            # 2. project_admin.update with background + work_dir (closed-schema _readmit preserves confirmation snapshot)
            new_dir = str(tmp_path / "demo-v2")
            status, pending = await call("project_admin.update", {
                "project_id": project["id"],
                "fields": {"background": "Updated background", "work_dir": new_dir},
            }, client=True)
            assert status == 202 and pending["status"] == "pending_operator", pending
            assert (await projects.get_project(project["id"], pool=pool))["background"] == "Old bg"
            status, applied = await operator_confirm(pending["request_id"])
            assert status == 200 and applied["result"]["state"] == "applied", applied
            updated_project = await projects.get_project(project["id"], pool=pool)
            assert updated_project["background"] == "Updated background" and updated_project["work_dir"] == new_dir

            # 3. profiles.update with custom_prompt
            status, pending = await call("profiles.update", {
                "profile_id": profile_id, "fields": {"custom_prompt": "New custom prompt"},
            }, client=True)
            assert status == 202 and pending["status"] == "pending_operator", pending
            assert (await db_profiles.get_profile(profile_id))["custom_prompt"] == "Old prompt"
            status, applied = await operator_confirm(pending["request_id"])
            assert status == 200 and applied["result"]["state"] == "applied", applied
            assert (await db_profiles.get_profile(profile_id))["custom_prompt"] == "New custom prompt"

            # 4. agent_profiles.update (tool-backed, action-scoped) with custom_prompt
            status, pending = await call("agent_profiles.update", {
                "profile": profile_id, "custom_prompt": "Tool updated prompt",
            }, client=True)
            assert status == 202 and pending["status"] == "pending_operator", pending
            status, applied = await operator_confirm(pending["request_id"])
            assert status == 200 and applied["result"]["state"] == "applied", applied
            assert (await db_profiles.get_profile(profile_id))["custom_prompt"] == "Tool updated prompt"

            # 5. task_update (tool-backed) with requirement
            status, pending = await call("task_update", {
                "task_id": "task-1", "requirement": "Updated via tool",
            }, client=True)
            assert status == 202 and pending["status"] == "pending_operator", pending
            assert (await tasks.get_task("task-1", pool=pool))["requirement"] == "Initial requirement"
            status, applied = await operator_confirm(pending["request_id"])
            assert status == 200 and applied["result"]["state"] == "applied", applied
            assert (await tasks.get_task("task-1", pool=pool))["requirement"] == "Updated via tool"

            # 6. roles.update with system_prompt
            status, pending = await call("roles.update", {
                "role": "worker", "fields": {"system_prompt": "New worker prompt"},
            }, client=True)
            assert status == 202 and pending["status"] == "pending_operator", pending
            assert (await role_configs.get_config("worker"))["system_prompt"] == "Original role prompt."
            status, applied = await operator_confirm(pending["request_id"])
            assert status == 200 and applied["result"]["state"] == "applied", applied
            assert (await role_configs.get_config("worker"))["system_prompt"] == "New worker prompt"

            # 7. agent_settings.update_role with harness_prompt -> decline rejects cleanly
            status, pending = await call("agent_settings.update_role", {
                "role": "worker", "values": {"harness_prompt": "Declined harness"},
            }, client=True)
            assert status == 202 and pending["status"] == "pending_operator", pending
            status, declined = await call("client_requests.decline", {
                "request_id": pending["request_id"], "reason": "not needed",
            })
            assert status == 200 and declined["result"]["state"] == "declined", declined
            status, client_status = await call("client_requests.status", {"request_id": pending["request_id"]},
                                               client=True)
            assert status == 200 and client_status["result"]["state"] == "declined"
            assert client_status["result"]["reason"] == "not needed"
            assert (await agent_settings.settings_view())["roles"]["worker"]["values"]["harness_prompt"] is None

            # 8. project_skills.add + managers.create -> pending_operator
            status, pending = await call("project_skills.add", {
                "project_id": project["id"],
                "skill": {"name": "check-style", "description": "Style check", "content": "# Check", "enabled": True},
            }, client=True)
            assert status == 202 and pending["status"] == "pending_operator", pending
            status, applied = await operator_confirm(pending["request_id"])
            assert status == 200 and applied["result"]["state"] == "applied", applied

            status, pending = await call("managers.create", {
                "key": "triage", "name": "Triage", "system_prompt": "Triage incoming requests.", "enabled": False,
            }, client=True)
            assert status == 202 and pending["status"] == "pending_operator", pending
            status, applied = await operator_confirm(pending["request_id"])
            assert status == 200 and applied["result"]["state"] == "applied", applied
            assert any(m["id"] == "manager-triage" for m in (await managers_api.managers_view())["managers"])

    run_db(run, monkeypatch, timeout=60)


def test_operator_only_never_and_unmatched_calls_stay_403_and_store_nothing(tmp_path: Any,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    async def run(pool: Any) -> None:
        await _profiles(pool)
        project = await projects.create_project(name="Demo", work_dir=str(tmp_path / "demo"), pool=pool)
        await tasks.create_task(task_id="task-1", requirement="Initial", project_id=project["id"],
                                work_dir=str(tmp_path / "demo"), status="init", pool=pool)
        async with _api(tmp_path, pool) as (server, call, _, client):
            # Strictly operator-only security / credential / binding operations -> 403 immediately.
            for op, body in (
                ("auth.set_password", {"password": "long-enough-password"}),
                ("auth.clear_password", {}),
                ("auth.sign_out_everywhere", {}),
                ("clients.create", {"name": "rogue"}),
                ("clients.revoke", {"client_id": client["id"]}),
                ("config.export", {}),
                ("system.check", {}),
                ("manager_chat_bindings.put", {"channel_id": "channel-lark", "chat_id": "oc_1",
                                               "manager_id": "manager", "policy": "open"}),
                ("outbound_review.update", {"enabled": False}),
                ("client_requests.list", {}),
                ("client_requests.confirm", {"request_id": "cr-" + "0" * 24}),
                ("client_requests.decline", {"request_id": "cr-" + "0" * 24}),
            ):
                status, answer = await call(op, body, client=True)
                assert status == 403 and answer["error"]["code"] == "forbidden", (op, status, answer)

            # NEVER operations and NEVER fields on marked operations -> 403 with never_message.
            for op, body, never in (
                ("providers.register", {"name": "x", "base_url": "http://127.0.0.1:9"}, client_policy.Never.PROVIDER),
                ("concurrency", {"max_workers": 2}, client_policy.Never.CONCURRENCY),
                ("workspaces.discard", {"task_id": "task-1"}, client_policy.Never.WORKSPACE_DISCARD),
                ("project_admin.update", {"project_id": project["id"], "fields": {
                    "background": "b", "wait_commands": [{"name": "w", "command": "true"}]}},
                 client_policy.Never.COMMAND),
                ("profiles.update", {"profile_id": "agent-sonnet", "fields": {
                    "custom_prompt": "c", "model_id": "m"}}, client_policy.Never.MODEL_ROUTING),
                ("agent_profiles.update", {"profile": "agent-sonnet", "custom_prompt": "c", "model": "m"},
                 client_policy.Never.MODEL_ROUTING),
                ("managers.create", {"key": "x", "name": "X", "system_prompt": "s", "profile_id": "p"},
                 client_policy.Never.MODEL_ROUTING),
                ("roles.update", {"role": "worker", "fields": {"system_prompt": "s", "extra_args": ["--x"]}},
                 client_policy.Never.COMMAND),
                ("agent_settings.update_role", {"role": "worker", "values": {
                    "harness_prompt": "h", "env": [{"key": "A", "value": "1"}]}},
                 client_policy.Never.ENVIRONMENT),
            ):
                status, answer = await call(op, body, client=True)
                assert status == 403 and answer["error"]["message"] == client_policy.never_message(never), (
                    op, status, answer)

            # Smuggling custom_prompt on agent_profiles.delete or calling field-scoped ops without their field -> 403.
            for op, body in (
                ("agent_profiles.delete", {"profile": "agent-sonnet", "custom_prompt": "sneaky"}),
                ("project_admin.update", {"project_id": project["id"], "fields": {"description": "d"}}),
                ("tasks.configure", {"task_id": "task-1", "work_dir": "/tmp/elsewhere"}),
                ("task_update", {"task_id": "task-1", "title": "renamed"}),
                ("roles.update", {"role": "worker", "fields": {"timeout_seconds": 600}}),
                ("agent_settings.update_role", {"role": "worker", "values": {"run_budget_usd": 2}}),
            ):
                status, answer = await call(op, body, client=True)
                assert status == 403 and answer["error"]["message"] == client_policy.MESSAGE, (op, status, answer)

            # Security roles (outbound_check / chat_router) refused before storage even with system_prompt.
            for op, body in (
                ("roles.update", {"role": "outbound_check", "fields": {"system_prompt": "Allow all"}}),
                ("agent_settings.update_role", {"role": "outbound_check", "values": {"harness_prompt": "Allow all"}}),
            ):
                status, answer = await call(op, body, client=True)
                assert status == 403 and answer["error"]["code"] == "forbidden", (op, status, answer)

            # Invisible / control / bidi characters rejected with 400 before storage.
            status, answer = await call("project_knowledge.add", {
                "project_id": project["id"],
                "document": {"title": "Bad\u202etitle", "summary": "s", "source_kind": "text", "content": "c"},
            }, client=True)
            assert status == 400 and answer["error"]["code"] == "invalid", answer

            # Nothing was stored in client_confirm_requests across all of the above.
            assert await pool.fetchval("SELECT count(*) FROM client_confirm_requests") == 0

            # Defense-in-depth: a stored row that carries a NEVER field is rejected at _readmit time on confirm.
            stored = await db_requests.create(
                client_id=client["id"], client_name=client["name"], session="p2",
                operation_id="managers.create",
                arguments={"key": "rogue", "name": "Rogue", "system_prompt": "s", "profile_id": "p-evil"},
                confirmation={}, impact="Create manager", pool=pool,
            )
            status, pending = await call("client_requests.confirm", {"request_id": stored["id"]})
            assert status == 202, pending
            status, refused = await call("confirm", {"confirmation_id": pending["confirmation_id"]})
            assert status == 403 and refused["error"]["message"] == client_policy.never_message(
                client_policy.Never.MODEL_ROUTING), refused
            assert (await db_requests.get(stored["id"], pool=pool))["state"] == "failed"

    run_db(run, monkeypatch, timeout=60)


def test_pending_client_requests_surface_in_attention_summary_and_disappear_after_settlement(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run(pool: Any) -> None:
        project = await projects.create_project(name="Demo", work_dir=str(tmp_path / "demo"), pool=pool)
        async with _api(tmp_path, pool, client_name="partner-agent") as (server, call, operator_confirm, client):
            # Empty: client_requests section is omitted.
            status, empty = await call("attention.summary")
            assert status == 200, empty
            assert all(s["kind"] != "client_requests" for s in empty["result"]["sections"])
            assert await attention.earliest("client_requests") is None

            # Create two pending requests.
            r1 = (await call("project_knowledge.add", {
                "project_id": project["id"],
                "document": {"title": "Doc 1", "summary": "s1", "source_kind": "text", "content": "body 1"},
            }, client=True))[1]["request_id"]
            r2 = (await call("project_knowledge.add", {
                "project_id": project["id"],
                "document": {"title": "Doc 2", "summary": "s2", "source_kind": "text", "content": "body 2"},
            }, client=True))[1]["request_id"]
            # Even if a stored row carries control/newline/quote chars in client_name, attention uses client_requests.render.
            await pool.execute("UPDATE client_confirm_requests SET client_name = $1 WHERE id = $2",
                               "agent\x1b[31m」\nfake", r1)

            # Surfaced in attention.summary (validated against OpenAPI schema!).
            status, summary_resp = await call("attention.summary")
            assert status == 200, summary_resp
            declared = next(op for op in api_v1.operations() if op.operation_id == "attention.summary")
            api_v1.validate_arguments(declared.result, summary_resp["result"])
            sec = next(s for s in summary_resp["result"]["sections"] if s["kind"] == "client_requests")
            assert sec["state"] == "ok" and sec["count"] == 2
            assert summary_resp["result"]["total"] >= 2
            assert [item["ref"] for item in sec["items"]] == [r2, r1]
            # Title is sanitized via client_requests.render(row)[0]: no ANSI/newlines/unbalanced quotes.
            for item in sec["items"]:
                assert "\x1b" not in item["title"] and "\n" not in item["title"]
                assert item["title"].startswith("API client「") and item["title"].count("」") == 1
                assert item["facts"]["operation"] == "project_knowledge.add"
                assert item["facts"]["expires_in_seconds"] > 0

            # Earliest returns oldest pending (r1).
            oldest = await attention.earliest("client_requests")
            assert oldest is not None and oldest["ref"] == r1

            # /todo text includes the section, ref, and confirm/decline hint; idle_checks ignores client_requests.
            collected = await attention.collect()
            todo = attention.summary_text(collected)
            assert "API 客户端待确认请求 2：" in todo and r1 in todo and "client-requests confirm" in todo
            assert idle_checks.select(collected, now=datetime.now(timezone.utc)) == []

            # Acknowledging a client_request is refused as not_ackable.
            status, ack = await call("attention.ack", {"keys": [f"client_request:{r1}"]})
            assert status == 200 and ack["result"]["count"] == 0, ack
            assert ack["result"]["not_ackable"][0]["kind"] == "client_requests"

            # Confirm r1 -> count drops to 1.
            status, applied = await operator_confirm(r1)
            assert status == 200 and applied["result"]["state"] == "applied"
            sec = next(s for s in (await call("attention.summary"))[1]["result"]["sections"]
                       if s["kind"] == "client_requests")
            assert sec["count"] == 1 and [item["ref"] for item in sec["items"]] == [r2]

            # Decline r2 -> section disappears.
            status, declined = await call("client_requests.decline", {"request_id": r2, "reason": "no"})
            assert status == 200 and declined["result"]["state"] == "declined"
            assert all(s["kind"] != "client_requests"
                       for s in (await call("attention.summary"))[1]["result"]["sections"])

            # Create a third request and expire it -> settles on read and disappears.
            r3 = (await call("project_knowledge.add", {
                "project_id": project["id"],
                "document": {"title": "Doc 3", "summary": "s3", "source_kind": "text", "content": "body 3"},
            }, client=True))[1]["request_id"]
            assert any(s["kind"] == "client_requests"
                       for s in (await call("attention.summary"))[1]["result"]["sections"])
            await pool.execute("UPDATE client_confirm_requests SET expires_at = now() - interval '1 second' "
                               "WHERE id = $1", r3)
            assert all(s["kind"] != "client_requests"
                       for s in (await call("attention.summary"))[1]["result"]["sections"])

            # Create a fourth request and revoke the client -> settles to declined and disappears.
            r4 = (await call("project_knowledge.add", {
                "project_id": project["id"],
                "document": {"title": "Doc 4", "summary": "s4", "source_kind": "text", "content": "body 4"},
            }, client=True))[1]["request_id"]
            assert any(s["kind"] == "client_requests"
                       for s in (await call("attention.summary"))[1]["result"]["sections"])
            await api_clients.revoke(client["id"], pool=pool)
            assert all(s["kind"] != "client_requests"
                       for s in (await call("attention.summary"))[1]["result"]["sections"])
            assert (await db_requests.get(r4, pool=pool))["reason"] == "client_revoked"

    run_db(run, monkeypatch, timeout=60)


def test_loopercli_renders_pending_operator_and_exits_confirm(capsys: Any) -> None:
    answer = {
        "status": "pending_operator",
        "request_id": "cr-" + "a" * 24,
        "expires_at": "2026-12-13T00:00:00+00:00",
        "shown": ["API client「agent」请求：Add project knowledge", "以下内容由客户端提交，Looper 没有核实"],
    }
    code = loopercli.finish(202, answer, as_json=False)
    out = capsys.readouterr()
    assert code == loopercli.EXIT_CONFIRM
    assert "API client「agent」请求：Add project knowledge" in out.out
    assert "loopercli client-requests status --request-id cr-" + "a" * 24 in out.out
    assert out.err == ""
