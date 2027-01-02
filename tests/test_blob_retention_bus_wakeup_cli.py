"""Regression tests for shared blob retention, HTTP bus wiring, room wake serialization,
work item wakeup delivery, and CLI contracts."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper import loopercli
from looper.agents import api_v1
from looper.agents import bot_mail as bot_mail_service
from looper.agents import bot_rooms as bot_rooms_service
from looper.agents import http_server as http_server_mod
from looper.agents import remote_exec, task_workspaces
from looper.agents import work_items as work_items_service
from looper.agents.bus import MessageJournal
from looper.agents.live_workers import LiveWorkerPool
from looper.agents.llmrec.capture import canonical
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType
from looper.agents.v1_domains import bot_mail as v1_bot_mail
from looper.agents.v1_domains import bot_rooms as v1_bot_rooms
from looper.agents.v1_domains import llm_requests as v1_llm_requests
from looper.agents.v1_domains import task_create as v1_task_create
from looper.db import bot_rooms as db_bot_rooms
from looper.db import llm_requests as db_llm_requests
from looper.db import live_workers as db_live_workers
from looper.db import session_prompts as db_session_prompts
from tests.db_support import DSN, run_db


# ---------------------------------------------------------------------------
# 1. Shared blob retention on llm_requests.purge(everything=True)
# ---------------------------------------------------------------------------


def test_purge_everything_does_not_truncate_blobs_when_snapshots_table_exists():
    executed: list[str] = []

    class FakeConn:
        async def execute(self, sql: str, *args):
            executed.append(" ".join(sql.split()))
            return "DELETE 0"

        async def fetchval(self, sql: str, *args):
            if "count(*)" in sql:
                return 0
            if "to_regclass('llmrec_blobs')" in sql:
                return True
            if "to_regclass('session_prompt_snapshots')" in sql:
                return True
            return 0

    result = asyncio.run(db_llm_requests.purge(FakeConn(), everything=True))
    assert result == {"requests": 0, "routes": 0}
    assert not any("TRUNCATE llmrec_blobs" in q for q in executed)
    assert any("LOCK TABLE llmrec_blobs IN EXCLUSIVE MODE" in q for q in executed)
    assert any("DELETE FROM llmrec_blobs" in q and "session_prompt_snapshots" in q for q in executed)


def test_purge_impact_mentions_snapshot_preservation(monkeypatch):
    class FakeConn:
        async def fetchval(self, sql: str, *args):
            return 7

        def transaction(self):
            class _Tx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    return False

            return _Tx()

    class FakePool:
        def acquire(self):
            class _Acq:
                async def __aenter__(self):
                    return FakeConn()

                async def __aexit__(self, *exc):
                    return False

            return _Acq()

    monkeypatch.setattr(v1_llm_requests, "get_pool", lambda: FakePool())
    op = next(o for o in v1_llm_requests.OPERATIONS if o.operation_id == "llm_requests.purge")
    text = asyncio.run(v1_llm_requests.impact(None, op, {"all": True}, None, {}))
    assert "7 recorded model requests" in text
    assert "Session prompt snapshots" in text


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL not set")
def test_purge_everything_preserves_session_prompt_snapshot_blobs_db():
    async def _run(pool):
        sys_text = "System prompt shared across snapshot and recording. " * 20
        sec_text = "Section body preserved exclusively by snapshot. " * 15
        first_user_text = "First user turn prompt preserved exclusively by snapshot. " * 15

        snap = await db_session_prompts.record_snapshot(
            session_key="bot:main:test-retention-1",
            session_kind="bot",
            bot_id="manager",
            system_prompt=sys_text,
            system_prompt_sections=[{"key": "rules", "label": "Rules", "text": sec_text}],
            first_user_prompt=first_user_text,
            pool=pool,
        )
        assert snap is not None
        sys_hash = snap["system_prompt_blob_hash"]
        fup_hash = snap["first_user_prompt_blob_hash"]
        sec_hash = snap["system_prompt_sections"][0]["blob_hash"]
        assert sys_hash and fup_hash and sec_hash

        # Case A: zero llm_requests rows, snapshots exist -> purge all must keep all snapshot blobs intact.
        async with pool.acquire() as conn, conn.transaction():
            res0 = await db_llm_requests.purge(conn, everything=True)
        assert res0 == {"requests": 0, "routes": 0}

        texts_after_zero = await db_session_prompts.fetch_blob_texts(
            [sys_hash, sec_hash, fup_hash], pool=pool
        )
        assert texts_after_zero[sys_hash] == sys_text
        assert texts_after_zero[sec_hash] == sec_text
        assert texts_after_zero[fup_hash] == first_user_text

        # Case B: insert a request-only blob and bump ref_count on the shared blob, then purge all.
        _, req_only_hash, req_only_bytes = db_session_prompts.sanitize_and_hash_text(
            "Request-only blob that should be removed by purge all. " * 10
        )
        async with pool.acquire() as conn, conn.transaction():
            await db_session_prompts._upsert_blobs(
                conn,
                {
                    req_only_hash: ("message", req_only_bytes),
                    sys_hash: ("system", canonical(sys_text)),
                },
            )
            await db_llm_requests.purge(conn, everything=True)

        async with pool.acquire() as conn:
            # Request-only blob must be removed; snapshot blobs must survive with ref_count >= 1.
            assert await conn.fetchval(
                "SELECT count(*) FROM llmrec_blobs WHERE content_hash = $1", req_only_hash
            ) == 0
            for h in (sys_hash, sec_hash, fup_hash):
                rc = await conn.fetchval(
                    "SELECT ref_count FROM llmrec_blobs WHERE content_hash = $1", h
                )
                assert rc is not None and rc >= 1
            # GC must not delete any snapshot-referenced blob even with grace_minutes=0.
            deleted_by_gc = await db_llm_requests.gc_unreferenced_blobs(conn, grace_minutes=0, batch=500)
            assert deleted_by_gc == 0

        texts_after_purge = await db_session_prompts.fetch_blob_texts(
            [sys_hash, sec_hash, fup_hash], pool=pool
        )
        assert texts_after_purge[sys_hash] == sys_text
        assert texts_after_purge[sec_hash] == sec_text
        assert texts_after_purge[fup_hash] == first_user_text

    run_db(_run)


# ---------------------------------------------------------------------------
# 2. HTTP Bot Mail & Bot Rooms bus injection
# ---------------------------------------------------------------------------


def test_http_server_wires_bus_on_init_and_attach_services():
    bus_a = SimpleNamespace(name="bus-a")
    bus_b = SimpleNamespace(name="bus-b")
    web_a = SimpleNamespace(_bus=bus_a)
    web_b = SimpleNamespace(_bus=None)

    server = http_server_mod.AgentHTTPServer(
        web_adapter=web_a,
        task_router=SimpleNamespace(),
        supervisor=SimpleNamespace(),
    )
    assert server._bus is bus_a
    assert server.bus is bus_a

    server.attach_services(
        drain=http_server_mod.DrainState(),
        web_adapter=web_b,
        task_router=SimpleNamespace(),
        supervisor=SimpleNamespace(),
        bus=bus_b,
    )
    assert server._bus is bus_b
    assert server.bus is bus_b


def test_v1_bot_mail_and_bot_rooms_resolve_bus_from_server_and_web_adapter(monkeypatch):
    bus_direct = SimpleNamespace(name="direct-bus")
    bus_fallback = SimpleNamespace(name="adapter-bus")
    captured: list[tuple[str, object]] = []

    monkeypatch.setattr(bot_mail_service, "require_enabled", AsyncMock(return_value=None))
    monkeypatch.setattr(bot_rooms_service, "require_enabled", AsyncMock(return_value=None))

    async def fake_send_mail(**kwargs):
        captured.append(("mail.send", kwargs.get("bus")))
        return {"thread": {}, "message": {}, "deduplicated": False}

    async def fake_reply_mail(**kwargs):
        captured.append(("mail.reply", kwargs.get("bus")))
        return {"thread": {}, "message": {}, "deduplicated": False}

    async def fake_post_message(**kwargs):
        captured.append(("rooms.post", kwargs.get("bus")))
        return {"message": {}, "woken_bots": [], "suppressed_bots": []}

    monkeypatch.setattr(bot_mail_service, "send_mail", fake_send_mail)
    monkeypatch.setattr(bot_mail_service, "reply_mail", fake_reply_mail)
    monkeypatch.setattr(bot_rooms_service, "post_message", fake_post_message)

    op_send = next(o for o in v1_bot_mail.OPERATIONS if o.operation_id == "bot_mail.send")
    op_reply = next(o for o in v1_bot_mail.OPERATIONS if o.operation_id == "bot_mail.reply")
    op_post = next(o for o in v1_bot_rooms.OPERATIONS if o.operation_id == "bot_rooms.post")

    server_direct = SimpleNamespace(_bus=bus_direct, _broadcaster=None)
    server_fallback = SimpleNamespace(_web_adapter=SimpleNamespace(_bus=bus_fallback), _broadcaster=None)

    asyncio.run(v1_bot_mail.run(
        server_direct, op_send,
        {"from_bot_id": "a", "to_bot_id": "b", "kind": "question", "subject": "hi", "body": "hello"},
        None, {},
    ))
    asyncio.run(v1_bot_mail.run(
        server_fallback, op_reply,
        {"message_id": "m1", "from_bot_id": "b", "body": "ack"},
        None, {},
    ))
    asyncio.run(v1_bot_rooms.run(
        server_direct, op_post,
        {"room_id": "r1", "body": "@b please check"},
        None, {},
    ))
    asyncio.run(v1_bot_rooms.run(
        server_fallback, op_post,
        {"room_id": "r1", "body": "@b please check"},
        None, {},
    ))

    assert captured == [
        ("mail.send", bus_direct),
        ("mail.reply", bus_fallback),
        ("rooms.post", bus_direct),
        ("rooms.post", bus_fallback),
    ]


# ---------------------------------------------------------------------------
# 3. Operator Bot Room wake serialization via real MessageJournal
# ---------------------------------------------------------------------------


def test_bot_room_wake_dispatcher_serializes_operator_and_bot_sources(monkeypatch, tmp_path: Path):
    journal = MessageJournal(tmp_path / "journal.jsonl")
    published: list[MessageEnvelope] = []
    dispatched_ids: list[int] = []
    failed_ids: list[tuple[int, str]] = []

    class JournaledBus:
        async def publish(self, envelope: MessageEnvelope) -> None:
            journal.append(envelope)
            published.append(envelope)

    pending_items = [
        {
            "outbox_id": 101,
            "room_id": "bgr_1",
            "room_name": "Ops Room",
            "room_topic": "Triage",
            "message_id": "msg_op_1",
            "sender_kind": "operator",
            "sender_id": "operator",
            "target_bot_id": "bot-alpha",
            "body": "@bot-alpha please investigate",
            "round_no": 1,
            "auto_round_count": 0,
            "max_auto_rounds": 6,
            "work_item_id": None,
            "target_host_id": None,
        },
        {
            "outbox_id": 102,
            "room_id": "bgr_1",
            "room_name": "Ops Room",
            "room_topic": "Triage",
            "message_id": "msg_bot_1",
            "sender_kind": "bot",
            "sender_id": "bot-alpha",
            "target_bot_id": "bot-beta",
            "body": "@bot-beta check logs",
            "round_no": 2,
            "auto_round_count": 1,
            "max_auto_rounds": 6,
            "work_item_id": None,
            "target_host_id": None,
        },
    ]

    monkeypatch.setattr(db_bot_rooms, "list_pending_outbox", AsyncMock(return_value=pending_items))

    async def fake_mark_dispatched(outbox_id: int, *, pool=None):
        dispatched_ids.append(outbox_id)

    async def fake_record_failure(outbox_id: int, error: str, *, max_attempts: int = 5, pool=None):
        failed_ids.append((outbox_id, error))
        return "pending"

    monkeypatch.setattr(db_bot_rooms, "mark_outbox_dispatched", fake_mark_dispatched)
    monkeypatch.setattr(db_bot_rooms, "record_outbox_failure", fake_record_failure)

    dispatcher = bot_rooms_service.BotRoomWakeDispatcher(bus=JournaledBus())
    summary = asyncio.run(dispatcher.dispatch_pending())

    assert summary == {"dispatched": 2, "failed": 0, "dead_letter": 0}
    assert dispatched_ids == [101, 102]
    assert failed_ids == []
    assert len(published) == 2

    # Operator source must be a valid AgentAddress that round-trips cleanly through MessageEnvelope.from_dict.
    op_env, bot_env = published
    assert isinstance(op_env.source, AgentAddress)
    assert op_env.source.agent_type == "channel"
    assert op_env.source.agent_id == "operator"
    assert op_env.source.channel == "web"
    assert MessageEnvelope.from_dict(op_env.to_dict()) == op_env
    assert MessageEnvelope.from_dict(bot_env.to_dict()) == bot_env


# ---------------------------------------------------------------------------
# 4. Work Item wakeup: real LiveWorkerPool signature + Manager USER_MESSAGE fallback
# ---------------------------------------------------------------------------


def test_work_item_wake_uses_real_live_worker_signature(monkeypatch):
    sig = inspect.signature(LiveWorkerPool.send_to_worker)
    received: list[dict[str, object]] = []

    class FakeLiveWorkers:
        async def send_to_worker(
            self,
            *,
            task_id: str,
            to: str,
            body: str,
            kind: str = "instruct",
            delivery: str = "steer",
            interrupt: bool = False,
            keep_open: bool | None = None,
            reply_to: int | None = None,
            resolved: bool | None = None,
        ):
            # Bind against real LiveWorkerPool.send_to_worker signature to catch drift.
            sig.bind(
                self,
                task_id=task_id,
                to=to,
                body=body,
                kind=kind,
                delivery=delivery,
                interrupt=interrupt,
                keep_open=keep_open,
                reply_to=reply_to,
                resolved=resolved,
            )
            received.append({"task_id": task_id, "to": to, "body": body, "kind": kind, "delivery": delivery})
            return {"delivered": True}

    monkeypatch.setattr(
        db_live_workers,
        "get_dispatch",
        AsyncMock(return_value={"id": "disp-42", "task_id": "task-99", "state": "idle"}),
    )

    item = {
        "item_id": "wi-1",
        "title": "Confirm deploy window",
        "version": 2,
        "manager_id": "manager",
        "worker_dispatch_id": "disp-42",
        "session_key": "workspace:web:ws-1234567890abcdef1234567890abcdef",
    }
    woke = asyncio.run(
        work_items_service.wake_work_item_owner(
            item,
            reason="answered",
            answers=[{"ask_id": "q1", "selected": ["opt_1"], "free_text": "go ahead"}],
            live_workers=FakeLiveWorkers(),
            bus=None,
        )
    )
    assert woke is True
    assert len(received) == 1
    assert received[0]["task_id"] == "task-99"
    assert received[0]["to"] == "disp-42"
    assert "[WorkItem Answered] Confirm deploy window" in str(received[0]["body"])


def test_work_item_wake_falls_back_to_manager_user_message_with_session_binding(monkeypatch):
    published: list[MessageEnvelope] = []

    class FakeBus:
        async def publish(self, env: MessageEnvelope) -> None:
            # Ensure envelope is serializable for journal persistence.
            assert MessageEnvelope.from_dict(env.to_dict()) == env
            published.append(env)

    class FailingLiveWorkers:
        async def send_to_worker(self, **kwargs):
            raise RuntimeError("worker gone")

    monkeypatch.setattr(
        db_live_workers,
        "get_dispatch",
        AsyncMock(return_value={"id": "disp-dead", "task_id": "task-99", "state": "released"}),
    )

    ws_key = "workspace:web:ws-0123456789abcdef0123456789abcdef"
    item_ws = {
        "item_id": "wi-2",
        "title": "Review patch",
        "version": 3,
        "manager_id": "bot-reviewer",
        "worker_dispatch_id": "disp-dead",
        "session_key": ws_key,
    }
    woke_ws = asyncio.run(
        work_items_service.wake_work_item_owner(
            item_ws,
            reason="waiting_wake_due",
            live_workers=FailingLiveWorkers(),
            bus=FakeBus(),
        )
    )
    assert woke_ws is True
    assert len(published) == 1
    env_ws = published[0]
    assert env_ws.message_type is MessageType.USER_MESSAGE
    assert env_ws.target.agent_id == "bot-reviewer"
    assert env_ws.metadata.get("target_session_key") == ws_key
    assert "[WorkItem Wake] Review patch" in env_ws.payload["text"]

    # Operator thread session key must also include web channel_context so _operator_session routes it.
    op_key = "op-0123456789abcdef0123456789abcdef"
    item_op = {
        "item_id": "wi-3",
        "title": "Answer operator thread",
        "version": 1,
        "manager_id": "manager",
        "session_key": op_key,
    }
    woke_op = asyncio.run(
        work_items_service.wake_work_item_owner(
            item_op,
            reason="answered",
            answers=[{"ask_id": "q1", "selected": [], "free_text": "ship it"}],
            live_workers=None,
            bus=FakeBus(),
        )
    )
    assert woke_op is True
    env_op = published[1]
    assert env_op.message_type is MessageType.USER_MESSAGE
    assert env_op.source.channel == "web"
    assert env_op.payload["channel_context"]["chat_id"] == op_key
    assert env_op.metadata.get("target_session_key") == op_key


# ---------------------------------------------------------------------------
# 5. CLI `create --on` honesty + config-based execution_host resolution
# ---------------------------------------------------------------------------


def _fake_create_doc(*, include_execution_host: bool = False) -> dict:
    props = {
        "project": {"type": "string"},
        "requirement": {"type": "string"},
        "title": {"type": "string"},
    }
    if include_execution_host:
        props["execution_host"] = {"type": "string"}
    return {
        "servers": [{"url": loopercli.API_PREFIX}],
        "paths": {
            "/ops/task_create": {
                "post": {
                    "operationId": "task_create",
                    "summary": "Create task",
                    "requestBody": {
                        "content": {"application/json": {"schema": {"type": "object", "properties": props}}}
                    },
                    "responses": {"200": {"content": {"application/json": {}}}},
                }
            },
            "/task_control/start": {
                "post": {
                    "operationId": "task_control.start",
                    "summary": "Start task",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"type": "object", "properties": {"task_id": {"type": "string"}}}
                            }
                        }
                    },
                    "responses": {"200": {"content": {"application/json": {}}}},
                }
            },
        },
    }


def test_cli_create_on_remote_host_fails_fast_when_endpoint_lacks_execution_host():
    calls: list[tuple[str, str, dict]] = []

    class FakeApi:
        def call(self, method, path, body=None, timeout=None):
            calls.append((method, path, dict(body or {})))
            if path.endswith("/execution_hosts/list"):
                return 200, {
                    "status": "ok",
                    "result": {
                        "remote_execution_enabled": True,
                        "hosts": [{"name": "devbox-1", "host_id": "h1", "host_kind": "ssh_devbox", "enabled": True}],
                    },
                }
            return 200, {"status": "ok", "result": {"task_id": "task-1"}}

    parser = loopercli.build_parser(_fake_create_doc(include_execution_host=False))
    args = parser.parse_args(["create", "--project", "demo", "--requirement", "run", "--on", "devbox-1", "--start"])
    ctx = SimpleNamespace(api=lambda: FakeApi(), as_json=True, session=None)

    with pytest.raises(loopercli.CliError, match="does not support binding a remote execution host"):
        args._run(args, ctx)

    # Must not have called task_create or task_control/start.
    assert [path for _, path, _ in calls] == [f"{loopercli.API_PREFIX}/execution_hosts/list"]


def test_cli_create_on_remote_host_sends_and_requires_server_confirmation(capsys):
    calls: list[tuple[str, str, dict]] = []

    class FakeApi:
        def __init__(self, confirm_host: str | None):
            self._confirm_host = confirm_host

        def call(self, method, path, body=None, timeout=None):
            calls.append((method, path, dict(body or {})))
            if path.endswith("/execution_hosts/list"):
                return 200, {
                    "status": "ok",
                    "result": {
                        "remote_execution_enabled": True,
                        "hosts": [{"name": "devbox-1", "host_id": "h1", "host_kind": "ssh_devbox", "enabled": True}],
                    },
                }
            if path.endswith("/ops/task_create"):
                res = {"task_id": "task-1"}
                if self._confirm_host is not None:
                    res["execution_host"] = self._confirm_host
                return 200, {"status": "ok", "result": res}
            return 200, {"status": "ok", "result": {"task_id": "task-1", "started": True}}

    parser = loopercli.build_parser(_fake_create_doc(include_execution_host=True))
    args = parser.parse_args(["create", "--project", "demo", "--requirement", "run", "--on", "devbox-1"])

    # Unconfirmed server response must fail rather than fabricating execution_host.
    with pytest.raises(loopercli.CliError, match="without confirming execution host"):
        args._run(args, SimpleNamespace(api=lambda: FakeApi(confirm_host=None), as_json=True, session=None))

    # Confirmed server response sends execution_host in body and prints server-confirmed result.
    calls.clear()
    rc = args._run(args, SimpleNamespace(api=lambda: FakeApi(confirm_host="devbox-1"), as_json=True, session=None))
    assert rc == 0
    create_call = next(c for c in calls if c[1].endswith("/ops/task_create"))
    assert create_call[2]["execution_host"] == "devbox-1"
    out = json.loads(capsys.readouterr().out)
    assert out["result"]["execution_host"] == "devbox-1"


def test_task_execution_target_reads_config_and_tasks_create_schema_accepts_execution_host(monkeypatch):
    op = api_v1.find("POST", "/api/v1/tasks/create")
    assert "execution_host" in op.request["properties"]

    seen: list[str | None] = []

    async def fake_resolve(*, on_host=None, task_host_id=None, **kwargs):
        seen.append(task_host_id)
        return remote_exec.ResolvedExecutionTarget(
            name=task_host_id or "local",
            host_kind="ssh_devbox" if task_host_id else "local",
            host_id="h1" if task_host_id else None,
            is_remote=bool(task_host_id),
        )

    monkeypatch.setattr(remote_exec, "resolve_execution_host", fake_resolve)
    asyncio.run(task_workspaces.resolve_task_execution_target({"config": {"execution_host": "devbox-1"}}))
    asyncio.run(task_workspaces.resolve_task_execution_target({"config": json.dumps({"execution_host": "devbox-2"})}))
    assert seen == ["devbox-1", "devbox-2"]


# ---------------------------------------------------------------------------
# 6. Generated CLI `--body` must not overwrite business `body` field
# ---------------------------------------------------------------------------


def test_generated_cli_body_json_preserves_business_body_field(monkeypatch, tmp_path: Path):
    doc = {
        "servers": [{"url": loopercli.API_PREFIX}],
        "paths": {
            "/live_workers/send": {
                "post": {
                    "operationId": "live_workers.send",
                    "summary": "Send message to a live worker",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "task_id": {"type": "string"},
                                        "to": {"type": "string"},
                                        "body": {"type": "string"},
                                    },
                                }
                            }
                        }
                    },
                    "responses": {"200": {"content": {"application/json": {}}}},
                }
            }
        },
    }
    payload = {"task_id": "task-1", "to": "@worker", "body": "please continue"}
    parser = loopercli.build_parser(doc)

    # Case 1: stdin ('-')
    monkeypatch.setattr(loopercli.sys, "stdin", io.StringIO(json.dumps(payload)))
    args_stdin = parser.parse_args(["live-workers", "send", "--body", "-"])
    assert loopercli.request_body(args_stdin, args_stdin._generated) == payload

    # Case 2: JSON file path + explicit flag override
    payload_file = tmp_path / "send.json"
    payload_file.write_text(json.dumps(payload), encoding="utf-8")
    args_file = parser.parse_args(["live-workers", "send", "--body", str(payload_file), "--to", "@reviewer"])
    assert loopercli.request_body(args_file, args_file._generated) == {
        "task_id": "task-1",
        "to": "@reviewer",
        "body": "please continue",
    }


# ---------------------------------------------------------------------------
# 7. Hand-written `worktree-diff` CLI connection initialization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv,expected_path",
    [
        (["worktree-diff", "files", "wt-1"], "/api/v1/worktree_diff/files"),
        (["worktree-diff", "patch", "wt-1", "src/app.py"], "/api/v1/worktree_diff/file_patch"),
        (["worktree-diff", "comments", "wt-1", "--status", "open"], "/api/v1/worktree_diff/comment_list"),
        (["worktree-diff", "inject", "wt-1", "--delivery", "steer"], "/api/v1/worktree_diff/comments_inject"),
    ],
)
def test_worktree_diff_cli_initializes_operator_connection_from_main(monkeypatch, tmp_path: Path, capsys, argv, expected_path):
    assert loopercli._needs_document(argv) is False

    token_file = tmp_path / "operator.token"
    token_file.write_text("op-secret-token\n", encoding="utf-8")
    token_file.chmod(0o600)
    calls: list[tuple[str, str, str, str, dict]] = []

    class FakeApi:
        def __init__(self, url: str, token: str, session: str | None = None):
            self.url = url
            self.token = token
            self.session = session

        def call(self, method: str, path: str, body=None, timeout=None):
            calls.append((self.url, self.token, method, path, dict(body or {})))
            return 200, {"status": "ok", "result": {"ok": True}}

    monkeypatch.setattr(loopercli, "Api", FakeApi)
    rc = loopercli.main([
        "--json",
        *argv,
        "--url",
        "http://127.0.0.1:8767",
        "--operator-token-file",
        str(token_file),
    ])
    assert rc == 0
    assert len(calls) == 1
    assert calls[0][:4] == ("http://127.0.0.1:8767", "op-secret-token", "POST", expected_path)
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"


def test_worktree_diff_cli_rejects_explicit_client_file_without_operator_token(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("LOOPER_OPERATOR_TOKEN_FILE", raising=False)
    client_path = tmp_path / "client.json"
    client_path.write_text("{}", encoding="utf-8")
    rc = loopercli.main(["--client-file", str(client_path), "worktree-diff", "files", "wt-1"])
    assert rc == loopercli.EXIT_USAGE
