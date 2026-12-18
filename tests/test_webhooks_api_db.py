"""Tests for migration 2680 (webhooks_gateway), /api/v1/webhooks/* operations, and POST /api/webhooks/<id>."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import api_v1, mobile_auth, operator_auth, webhooks
from looper.agents.http_server import AgentHTTPServer
from looper.agents.v1_domains import webhooks as webhooks_domain
from tests.time_scale_support import time_scale


def test_webhooks_operations_registered_and_mobile_read_only_guarded():
    op_ids = {op.operation_id for op in webhooks_domain.OPERATIONS}
    assert op_ids == {
        "webhooks.list",
        "webhooks.create",
        "webhooks.update",
        "webhooks.delete",
        "webhooks.rotate_secret",
        "webhooks.deliveries_list",
        "webhooks.test_fire",
    }
    for op in webhooks_domain.OPERATIONS:
        assert op.operator_only is True
        found = api_v1.find(op.method, op.path)
        assert found is not None and found.operation_id == op.operation_id
        if op.operation_id in ("webhooks.list", "webhooks.deliveries_list"):
            assert mobile_auth.is_read_only_allowed(op) is True
        else:
            assert mobile_auth.is_read_only_allowed(op) is False

    assert operator_auth.access("/api/webhooks/demo-hook") is operator_auth.Access.WEBHOOK
    assert operator_auth.access("/api/v1/webhooks/list") is operator_auth.Access.CLIENT


async def _http_post(
    port: int, path: str, body: bytes, *, headers: dict[str, str] | None = None, method: str = "POST"
) -> tuple[int, dict[str, str], str]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        hdrs = {
            "Host": f"127.0.0.1:{port}",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "Connection": "close",
            **(headers or {}),
        }
        raw_head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
        writer.write(raw_head.encode("utf-8") + body)
        try:
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        async with asyncio.timeout(5 * time_scale()):
            raw = (await reader.read()).decode("utf-8", errors="replace")
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionResetError, BrokenPipeError):
            pass
    head, _, resp_body = raw.partition("\r\n\r\n")
    lines = head.split("\r\n")
    parsed_headers: dict[str, str] = {}
    for line in lines[1:]:
        if ": " in line:
            k, v = line.split(": ", 1)
            parsed_headers[k.lower()] = v
    return int(lines[0].split()[1]), parsed_headers, resp_body


def test_webhooks_migration_v1_and_http_inbound_round_trip(tmp_path: Path):
    from looper.db import connection, tasks as db_tasks, webhooks as db_webhooks
    from tests.db_support import DSN, fresh_connection

    if not DSN:
        pytest.skip("requires disposable LOOPER_TEST_DATABASE_URL")

    async def scenario():
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            assert not await connection.schema_change_pending(conn)
            for table in ("webhooks", "webhook_deliveries"):
                assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)

        await connection.init_pool(DSN)
        server: AgentHTTPServer | None = None
        try:
            async with connection.get_pool().acquire() as conn:
                await connection.ensure_schema(conn)

            static_dir = tmp_path / "static"
            static_dir.mkdir()
            (static_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")
            runtime_root = tmp_path / "runtime"
            runtime_root.mkdir()

            dispatched_manager: list[dict] = []
            server = AgentHTTPServer(
                port=0,
                operator_token="operator_" + "x" * 32,
                static_dir=static_dir,
                runtime_root=runtime_root,
                web_adapter=SimpleNamespace(_bus=None),
                task_router=SimpleNamespace(has_planner=lambda _tid: False),
                supervisor=SimpleNamespace(bus=None),
            )

            async def fake_manager_dispatch(**kwargs):
                dispatched_manager.append(kwargs)

            server._dispatch_webhook_manager = fake_manager_dispatch  # type: ignore[attr-defined]
            await server.start()
            port = server._server.sockets[0].getsockname()[1]

            # 1) Create webhook via v1 domain
            create_op = api_v1.find("POST", "/api/v1/webhooks/create")
            assert create_op is not None
            created = await webhooks_domain.run(
                server,
                create_op,
                {
                    "webhook_id": "gh-pr-alerts",
                    "name": "GitHub PR Alerts",
                    "target_kind": "manager",
                    "target_manager_id": "manager",
                    "where_rules": [{"path": "action", "op": "in", "value": ["opened", "synchronize"]}],
                    "pick_paths": ["action", "repo.full_name", "pr.number", "pr.title"],
                    "subject_from": ["repo.full_name", "pr.number"],
                    "prompt_template": "Check this PR event.",
                },
                api_v1.OPERATOR,
                {},
            )
            secret = created["signing_secret"]
            assert secret.startswith("whsec_")
            assert created["webhook"]["webhook_id"] == "gh-pr-alerts"
            assert created["webhook"]["endpoint_path"] == "/api/webhooks/gh-pr-alerts"

            # List does not leak signing secret
            list_op = api_v1.find("POST", "/api/v1/webhooks/list")
            listed = await webhooks_domain.run(server, list_op, {}, api_v1.OPERATOR, {})
            assert len(listed["webhooks"]) == 1
            assert secret not in json.dumps(listed)

            # 2) Pre-auth HTTP POST with invalid signature -> 401
            payload_1 = json.dumps({
                "action": "opened",
                "repo": {"full_name": "acme/web"},
                "pr": {"number": 101, "title": "Add gateway"},
            }).encode("utf-8")
            status, _, _ = await _http_post(
                port,
                "/api/webhooks/gh-pr-alerts",
                payload_1,
                headers={"X-Hub-Signature-256": "sha256=" + "0" * 64},
            )
            assert status == 401

            # Non-POST -> 405
            status, _, _ = await _http_post(port, "/api/webhooks/gh-pr-alerts", b"", method="GET")
            assert status == 405

            # Oversized body (>256 KiB) -> 413 before reading (send header only so Linux TCP doesn't RST unread body)
            status, _, _ = await _http_post(
                port,
                "/api/webhooks/gh-pr-alerts",
                b"",
                headers={"Content-Length": str(webhooks.WEBHOOK_BODY_MAX_BYTES + 32)},
            )
            assert status == 413

            # 3) Valid signed delivery -> 200 accepted
            sig_1 = webhooks.sign_payload(secret, payload_1)
            status, _, body_1 = await _http_post(
                port,
                "/api/webhooks/gh-pr-alerts",
                payload_1,
                headers={"X-Hub-Signature-256": sig_1, "X-GitHub-Delivery": "evt-001"},
            )
            assert status == 200
            data_1 = json.loads(body_1)
            assert data_1["status"] == "accepted"
            assert data_1["subject_key"] == "repo.full_name=acme/web|pr.number=101"
            assert data_1["target_ref"].startswith("session:webhook:gh-pr-alerts:")
            assert len(dispatched_manager) == 1
            assert "[UNTRUSTED WEBHOOK CONTENT webhook=gh-pr-alerts" in dispatched_manager[0]["text"]

            # 4) Duplicate external_event_id -> 200 duplicate without re-dispatching
            status, _, body_dup = await _http_post(
                port,
                "/api/webhooks/gh-pr-alerts",
                payload_1,
                headers={"X-Hub-Signature-256": sig_1, "X-GitHub-Delivery": "evt-001"},
            )
            assert status == 200
            assert json.loads(body_dup)["status"] == "duplicate"
            assert len(dispatched_manager) == 1

            # 5) Same subject, new external_event_id -> 200 folded into same manager thread
            payload_2 = json.dumps({
                "action": "synchronize",
                "repo": {"full_name": "acme/web"},
                "pr": {"number": 101, "title": "Add gateway (updated)"},
            }).encode("utf-8")
            sig_2 = webhooks.sign_payload(secret, payload_2)
            status, _, body_2 = await _http_post(
                port,
                "/api/webhooks/gh-pr-alerts",
                payload_2,
                headers={"X-Hub-Signature-256": sig_2, "X-GitHub-Delivery": "evt-002"},
            )
            assert status == 200
            data_2 = json.loads(body_2)
            assert data_2["status"] == "folded"
            assert data_2["target_ref"] == data_1["target_ref"]
            assert len(dispatched_manager) == 2
            assert dispatched_manager[1]["session_id"] == dispatched_manager[0]["session_id"]

            # 6) Unmatched where rule -> 202 filtered
            payload_3 = json.dumps({
                "action": "closed",
                "repo": {"full_name": "acme/web"},
                "pr": {"number": 101, "title": "Closed"},
            }).encode("utf-8")
            sig_3 = webhooks.sign_payload(secret, payload_3)
            status, _, body_3 = await _http_post(
                port,
                "/api/webhooks/gh-pr-alerts",
                payload_3,
                headers={"X-Hub-Signature-256": sig_3, "X-GitHub-Delivery": "evt-003"},
            )
            assert status == 202
            assert json.loads(body_3)["status"] == "filtered"
            assert len(dispatched_manager) == 2

            # 7) Rotate secret -> old secret fails 401, new secret works
            rotate_op = api_v1.find("POST", "/api/v1/webhooks/rotate_secret")
            rotated = await webhooks_domain.run(
                server, rotate_op, {"webhook_id": "gh-pr-alerts"}, api_v1.OPERATOR, {}
            )
            new_secret = rotated["signing_secret"]
            assert new_secret != secret
            status, _, _ = await _http_post(
                port,
                "/api/webhooks/gh-pr-alerts",
                payload_2,
                headers={"X-Hub-Signature-256": sig_2, "X-GitHub-Delivery": "evt-004"},
            )
            assert status == 401

            # 8) test_fire and deliveries_list via v1
            test_fire_op = api_v1.find("POST", "/api/v1/webhooks/test_fire")
            fired = await webhooks_domain.run(
                server,
                test_fire_op,
                {
                    "webhook_id": "gh-pr-alerts",
                    "payload": {"action": "opened", "repo": {"full_name": "acme/web"}, "pr": {"number": 202}},
                },
                api_v1.OPERATOR,
                {},
            )
            assert fired["http_status"] == 200
            assert fired["status"] == "accepted"

            deliveries_op = api_v1.find("POST", "/api/v1/webhooks/deliveries_list")
            deliv = await webhooks_domain.run(
                server, deliveries_op, {"webhook_id": "gh-pr-alerts", "limit": 20}, api_v1.OPERATOR, {}
            )
            statuses = {d["status"] for d in deliv["deliveries"]}
            assert {"accepted", "duplicate", "folded", "filtered"} <= statuses

            # 9) Task target folding into active non-terminal task
            pool = connection.get_pool()
            await pool.execute(
                "INSERT INTO projects (id, name, work_dir) VALUES ('proj-wh', 'Webhook Proj', $1) "
                "ON CONFLICT (id) DO NOTHING",
                str(tmp_path),
            )
            task_wh = await webhooks_domain.run(
                server,
                create_op,
                {
                    "webhook_id": "ci-failures",
                    "name": "CI Failures",
                    "target_kind": "task",
                    "target_project_id": "proj-wh",
                    "subject_from": ["pipeline.id"],
                },
                api_v1.OPERATOR,
                {},
            )
            created_tasks: list[str] = []

            async def fake_create_task(**kwargs):
                tid = f"task-wh-{len(created_tasks) + 1}"
                await pool.execute(
                    "INSERT INTO tasks (id, project_id, requirement, status, workspace_dir) "
                    "VALUES ($1, $2, $3, 'running', $4)",
                    tid,
                    kwargs["project_id"],
                    kwargs["requirement"],
                    str(tmp_path),
                )
                created_tasks.append(tid)
                return tid

            server._create_webhook_task = fake_create_task  # type: ignore[attr-defined]
            ci_body = json.dumps({"pipeline": {"id": "pipe-77"}, "error": "OOM"}).encode("utf-8")
            ci_sig = webhooks.sign_payload(task_wh["signing_secret"], ci_body)
            st1, _, b1 = await _http_post(
                port, "/api/webhooks/ci-failures", ci_body, headers={"X-Hub-Signature-256": ci_sig}
            )
            assert st1 == 200
            d1 = json.loads(b1)
            assert d1["status"] == "accepted"
            assert d1["target_ref"] == "task:task-wh-1"

            # Second delivery for same active task folds as a durable task supplement
            st2, _, b2 = await _http_post(
                port, "/api/webhooks/ci-failures", ci_body, headers={"X-Hub-Signature-256": ci_sig}
            )
            assert st2 == 200
            d2 = json.loads(b2)
            assert d2["status"] == "folded"
            assert d2["target_ref"] == "task:task-wh-1"
            supplements = await pool.fetch(
                "SELECT via, from_operator, summary FROM task_journal WHERE task_id = 'task-wh-1' AND kind = 'supplement'"
            )
            assert len(supplements) == 1
            assert supplements[0]["via"] == "webhook"
            assert supplements[0]["from_operator"] is False

            # Delete cleans up DB and local secret file
            delete_op = api_v1.find("POST", "/api/v1/webhooks/delete")
            deleted = await webhooks_domain.run(
                server, delete_op, {"webhook_id": "gh-pr-alerts"}, api_v1.OPERATOR, {}
            )
            assert deleted["deleted"] == "gh-pr-alerts"
            assert await db_webhooks.get_webhook("gh-pr-alerts") is None
            assert webhooks.read_secret_sync(runtime_root, "gh-pr-alerts") is None
            assert await db_tasks.get_task("task-wh-1") is not None
        finally:
            if server is not None:
                await server.stop()
            await connection.close_pool()

    asyncio.run(scenario())
