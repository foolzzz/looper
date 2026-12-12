"""Task controls and edits through authenticated v1 HTTP, read back from disposable PostgreSQL."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1
from looper.agents.bus import MessageBus
from looper.agents.message import MANAGER_ADDRESS, TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.ops.client_policy import MESSAGE as CLIENT_REFUSAL
from looper.agents.ops.clients import ClientOps
from looper.agents.ops.service import Platform
from looper.agents.tiers.task import PlannerAgent, TaskRouter
from looper.db import api_clients, journal, projects, task_changes, tasks
from tests.db_support import DSN, run_db
from tests.test_api_v1_auth import _bearer, _send, _serving
from tests.test_operator_auth import TOKEN

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


async def _task(pool, state):
    project = await projects.create_project(name="Demo", work_dir="/demo", pool=pool)
    await tasks.create_task(task_id="task-a", status=state, requirement="build calc",
                            project_id=project["id"], work_dir="/demo", pool=pool)


@asynccontextmanager
async def _controls(tmp_path, *, planner=False):
    async with _serving(tmp_path) as server:
        bus = MessageBus(runtime_root=tmp_path)
        server._task_router = SimpleNamespace(has_planner=lambda _: planner)
        server._supervisor = SimpleNamespace(bus=bus)
        server._web_adapter = SimpleNamespace(_address=channel_address("web", "web"))
        server._client_ops = ClientOps(Platform(bus=bus, task_router=server._task_router))

        async def post(path, data, *, token=TOKEN, session="one"):
            status, _, answer = await _send(server, "POST " + path,
                {**_bearer(token), "X-Looper-Session": session}, json.dumps(data))
            return status, answer

        yield server, bus, post


def _messages(bus, address="task-router"):
    queue, messages = bus.get_queue(address), []
    while not queue.empty():
        messages.append(queue.get_nowait())
    return messages


@pytest.mark.parametrize(("action", "state", "message", "mode", "legacy"), [
    ("start", "init", MessageType.TASK_START, None, "/api/tasks/task-a/start"),
    ("stop", "waiting_user", MessageType.TASK_STOP, None, "/api/tasks/stop"),
    ("restart", "stopped", MessageType.TASK_RESTART, "continue", "/api/tasks/start"),
    ("start_over", "failed", MessageType.TASK_RESTART, "start_over", "/api/tasks/start"),
    ("cancel", "executing", MessageType.TASK_CANCEL, None, "/api/tasks/cancel"),
])
def test_operator_control_replaces_legacy_and_dispatches_once(tmp_path, monkeypatch, action, state, message, mode, legacy):
    async def run(pool):
        await _task(pool, state)
        async with _controls(tmp_path) as (server, bus, post):
            status, _, _ = await _send(server, "POST " + legacy, _bearer(TOKEN), '{"task_id":"task-a"}')
            assert status == 404
            status, answer = await post("/api/v1/ops/task_control/" + action, {"task_id": "task-a"})
            assert status == 200 and answer["status"] == "ok", answer
            operation = next(op for op in api_v1.operations() if op.operation_id == "task_control." + action)
            api_v1.validate_arguments(operation.result, answer["result"])
            assert [(e.message_type, e.payload) for e in _messages(bus)] == [
                (message, {"task_id": "task-a", **({"mode": mode} if mode else {})})]
    run_db(run, monkeypatch, timeout=20)


@pytest.mark.parametrize(("action", "state"), [
    ("start", "stopped"), ("stop", "init"), ("stop", "draft"), ("restart", "completed"),
    ("start_over", "verifying"), ("cancel", "init"),
])
def test_invalid_transition_is_409_and_never_dispatches(tmp_path, monkeypatch, action, state):
    async def run(pool):
        await _task(pool, state)
        async with _controls(tmp_path) as (_, bus, post):
            status, answer = await post("/api/v1/ops/task_control/" + action, {"task_id": "task-a"})
            assert status == 409 and answer["error"]["code"] == "conflict"
            assert _messages(bus) == []
    run_db(run, monkeypatch, timeout=20)


@pytest.mark.parametrize(("state", "target", "kind"), [
    ("init", MANAGER_ADDRESS, MessageType.TASK_START),
    ("init", TASK_ROUTER_ADDRESS, MessageType.STATUS_UPDATE),
    ("completed", TASK_ROUTER_ADDRESS, MessageType.TASK_START),
])
def test_stop_requires_an_active_task_or_its_pending_router_start(tmp_path, monkeypatch, state, target, kind):
    async def run(pool):
        await _task(pool, state)
        async with _controls(tmp_path) as (_, bus, post):
            envelope = MessageEnvelope.create(
                source=MANAGER_ADDRESS, target=target, message_type=kind, payload={"task_id": "task-a"})
            await bus.publish(envelope)
            status, answer = await post("/api/v1/ops/task_control/stop", {"task_id": "task-a"})
            assert status == 409 and answer["error"]["code"] == "conflict"
            assert _messages(bus, target.agent_id) == [envelope]
            assert _messages(bus) == []
            await bus.shutdown()

    run_db(run, monkeypatch, timeout=20)


@pytest.mark.parametrize("window", ["queued", "queued_draft", "claiming", "declined", "removed", "new_run"])
def test_stop_after_start_before_router_claim(tmp_path, monkeypatch, window):
    async def run(pool):
        initial = "draft" if window == "queued_draft" else "init"
        queued = window in ("queued", "queued_draft")
        await _task(pool, initial)
        if window == "queued":
            task = await tasks.get_task("task-a", pool=pool)
            await tasks.create_task(task_id="other", status="init", requirement="other work",
                                    project_id=task["project_id"], work_dir=task["work_dir"], pool=pool)
        async with _controls(tmp_path) as (_, bus, post):
            ended = AsyncMock()
            router = TaskRouter(runtime_root=tmp_path, on_task_end=ended)
            monkeypatch.setattr(PlannerAgent, "start", AsyncMock())
            planner_stop = AsyncMock()
            monkeypatch.setattr(PlannerAgent, "stop", planner_stop)
            claiming, release, handled = asyncio.Event(), asyncio.Event(), asyncio.Event()
            claim = tasks.start_ready_task
            handle = router._handle
            stops_seen = 0

            async def hold_claim(task_id):
                claiming.set()
                await release.wait()
                if window == "declined":
                    return None
                if window == "removed":
                    await pool.execute("DELETE FROM tasks WHERE id = $1", task_id)
                    return None
                row = await claim(task_id)
                if window == "new_run":
                    await pool.execute("UPDATE tasks SET run_no = run_no + 1 WHERE id = $1", task_id)
                return row

            async def observe(envelope):
                nonlocal stops_seen
                await handle(envelope)
                if envelope.message_type is MessageType.TASK_STOP:
                    stops_seen += 1
                    if stops_seen == 2:
                        handled.set()

            monkeypatch.setattr(tasks, "start_ready_task", hold_claim)
            monkeypatch.setattr(router, "_handle", observe)
            body = {"task_id": "task-a"}
            try:
                if not queued:
                    await router.start(bus)
                status, answer = await post("/api/v1/ops/task_control/start", body)
                assert status == 200, answer
                async with asyncio.timeout(5):
                    if not queued:
                        await claiming.wait()
                    assert (await tasks.get_task("task-a", pool=pool))["status"] == initial
                    stop_path = "/api/v1/ops/task_control/stop"
                    if window == "queued":
                        status, answer = await post(stop_path, {"task_id": "other"})
                        assert status == 409 and answer["error"]["code"] == "conflict"
                    for status, answer in await asyncio.gather(post(stop_path, body), post(stop_path, body)):
                        assert status == 200 and answer["result"]["stopped"], answer
                    if queued:
                        await router.start(bus)
                    release.set()
                    await handled.wait()

                row = await tasks.get_task("task-a", pool=pool)
                if queued or window == "claiming":
                    assert row["status"] == "stopped"
                    ended.assert_awaited_once_with("task-a", "stopped")
                    planner_stop.assert_awaited_once()
                else:
                    assert (row and row["status"]) == {"declined": "init", "removed": None, "new_run": "running"}[window]
                    ended.assert_not_awaited()
                    planner_stop.assert_not_awaited()
                if queued or window in ("claiming", "declined"):
                    status, answer = await post(stop_path, body)
                    assert status == 409 and answer["error"]["code"] == "conflict"
            finally:
                await router.stop()
                await bus.shutdown()

    run_db(run, monkeypatch, timeout=20)


@pytest.mark.parametrize(("discard", "state"), [
    ("router_exit", "init"),
    ("shutdown", "draft"),
    ("drain_queue", "init"),
    ("take_queue", "draft"),
])
def test_stop_refuses_after_pending_start_is_discarded(tmp_path, monkeypatch, discard, state):
    async def run(pool):
        await _task(pool, state)
        async with _controls(tmp_path) as (_, bus, post):
            body = {"task_id": "task-a"}
            try:
                status, answer = await post("/api/v1/ops/task_control/start", body)
                assert status == 200, answer
                assert bus.has_pending_task_start("task-a")
                if discard == "router_exit":
                    router = TaskRouter(runtime_root=tmp_path)
                    router._bus = bus
                    await router._message_loop()
                    assert bus.get_queue("task-router").empty()
                elif discard == "shutdown":
                    await bus.shutdown()
                elif discard == "drain_queue":
                    assert len(await bus.drain_queue("task-router")) == 1
                else:
                    assert len(bus.take_queue("task-router")) == 1

                status, answer = await post("/api/v1/ops/task_control/stop", body)
                assert status == 409 and answer["error"]["code"] == "conflict", answer
                assert not bus._pending_task_starts
            finally:
                await bus.shutdown()

    run_db(run, monkeypatch, timeout=20)


@pytest.mark.parametrize(("action", "state"), [("cancel", "executing"), ("start_over", "failed")])
def test_client_control_of_a_task_it_did_not_create_is_refused_and_its_own_task_runs(
        tmp_path, monkeypatch, action, state):
    async def run(pool):
        await _task(pool, state)
        first, token = await api_clients.create("first", pool=pool)
        _, other = await api_clients.create("other", pool=pool)
        async with _controls(tmp_path) as (_, bus, post):
            path, body = "/api/v1/ops/task_control/" + action, {"task_id": "task-a"}
            # A task the client did not create (no client, or another client's) is the operator's.
            for token_of in (token, other):
                status, answer = await post(path, body, token=token_of)
                assert status == 403 and answer["error"] == {"code": "forbidden", "message": CLIENT_REFUSAL}, answer
                assert "confirmation_id" not in answer and _messages(bus) == []
                if token_of is token:
                    await pool.execute("UPDATE tasks SET client_id = $1 WHERE id = 'task-a'", first["id"])
            # The creating client controls its own task; another client is still refused.
            status, answer = await post(path, body, token=other)
            assert status == 403 and answer["error"]["message"] == CLIENT_REFUSAL and _messages(bus) == []
            status, answer = await post(path, body, token=token)
            if status == 202:  # a high action waits for the same client's confirmation, as before
                assert answer["status"] == "needs_confirmation" and _messages(bus) == []
                status, answer = await post("/api/v1/confirm", {"confirmation_id": answer["confirmation_id"]},
                                            token=token)
            assert status == 200 and answer["status"] == "ok", answer
            assert len(_messages(bus)) == 1
    run_db(run, monkeypatch, timeout=20)


def test_a_clients_confirmation_is_bound_to_its_client_and_session_and_is_single_use(tmp_path, monkeypatch):
    async def run(pool):
        await _task(pool, "executing")
        first, token = await api_clients.create("first", pool=pool)
        _, other_token = await api_clients.create("other", pool=pool)
        await pool.execute("UPDATE tasks SET client_id = $1 WHERE id = 'task-a'", first["id"])
        path, body = "/api/v1/ops/task_control/cancel", {"task_id": "task-a"}
        async with _controls(tmp_path) as (_, bus, post):
            async def still_executing_and_quiet():
                assert (await tasks.get_task("task-a", pool=pool))["status"] == "executing"
                assert _messages(bus) == []

            status, asked = await post(path, body, token=token, session="one")
            assert status == 202 and asked["status"] == "needs_confirmation", asked
            await still_executing_and_quiet()
            # Asking again in the same client and session replaces the first confirmation.
            status, again = await post(path, body, token=token, session="one")
            assert status == 202 and again["confirmation_id"] != asked["confirmation_id"], again
            await still_executing_and_quiet()
            status, answer = await post("/api/v1/confirm", {"confirmation_id": asked["confirmation_id"]},
                                        token=token, session="one")
            assert status == 404 and answer["error"]["code"] == "not_found", answer
            await still_executing_and_quiet()

            # Neither another session of the same client, another client, nor the operator can confirm it.
            for headers in ({"token": token, "session": "two"}, {"token": other_token, "session": "one"},
                            {"token": TOKEN, "session": "one"}):
                status, answer = await post("/api/v1/confirm",
                                            {"confirmation_id": again["confirmation_id"]}, **headers)
                assert status == 404 and answer["error"]["code"] == "not_found", (headers, answer)
                await still_executing_and_quiet()

            # The asking client in the asking session runs it once: one cancel message, then the confirmation is spent.
            status, answer = await post("/api/v1/confirm", {"confirmation_id": again["confirmation_id"]},
                                        token=token, session="one")
            assert status == 200 and answer["status"] == "ok" and answer["result"]["cancelled"] is True, answer
            assert [(e.message_type, e.payload) for e in _messages(bus)] == [
                (MessageType.TASK_CANCEL, {"task_id": "task-a"})]
            # The message waits for the TaskRouter here, so the database row is still executing.
            assert (await tasks.get_task("task-a", pool=pool))["status"] == "executing"
            status, answer = await post("/api/v1/confirm", {"confirmation_id": again["confirmation_id"]},
                                        token=token, session="one")
            assert status == 404 and answer["error"]["code"] == "not_found", answer
            assert _messages(bus) == []
            rows = await pool.fetch("SELECT status FROM manager_actions WHERE client_id = $1", first["id"])
            assert [row["status"] for row in rows].count("ok") == 1
    run_db(run, monkeypatch, timeout=20)


def test_title_is_idempotent_and_requirement_versions_are_written_once(tmp_path, monkeypatch):
    async def run(pool):
        await _task(pool, "executing")
        async with _controls(tmp_path, planner=True) as (server, bus, post):
            for path, data in (("title", {"title": "Demo"}), ("requirement", {"requirement": "Build v2"})):
                status, _, _ = await _send(server, "PUT /api/tasks/task-a/" + path, _bearer(TOKEN), json.dumps(data))
                assert status == 404
            for _ in range(2):
                status, answer = await post("/api/v1/ops/task_update", {"task_id": "task-a", "title": "  Demo\n task "})
                assert status == 200 and answer["result"] == {"task_id": "task-a", "title": "Demo task", "changed": ["title"]}
            notes = await journal.list_entries("task-a", pool=pool)
            assert len(notes) == 1 and notes[0]["delivered_at"] is not None
            assert (await tasks.get_task("task-a", pool=pool))["title"] == "Demo task"
            status, answer = await post("/api/v1/tasks/requirement_update", {"task_id": "task-a", "requirement": "Build v2"})
            assert status == 200 and answer["result"] == {"task_id": "task-a", "version": 2, "requirement": "Build v2"}
            versions = await task_changes.requirement_versions("task-a", pool=pool)
            assert [(v["version"], v["text"]) for v in versions] == [(1, "build calc"), (2, "Build v2")]
            assert versions[0]["delivered_at"] is not None and versions[1]["delivered_at"] is None
            assert (await tasks.get_task("task-a", pool=pool))["requirement"] == "Build v2"
            assert len(await journal.list_entries("task-a", pool=pool)) == 1
            assert [e.message_type for e in _messages(bus, "planner-task-a")] == [MessageType.TASK_CHANGE]
    run_db(run, monkeypatch, timeout=20)


@pytest.mark.parametrize(("state", "body", "code"), [
    ("completed", {"requirement": "Build v2"}, 409),
    ("init", {"requirement": "build calc"}, 400),
    *[("init", {"requirement": text}, 400) for text in ("", "  ", None, 7, "x" * 32001)],
    ("init", {"requirement": "Build v2", "extra": True}, 400),
    *[("init", {"requirement": "Build v2", "expected_version": value}, 400)
      for value in (None, True, "1", 1.5)],
    ("init", {"requirement": "build calc", "expected_version": 1}, 400),
    ("init", {}, 400),
    *[("init", {"task_id": value, "requirement": "Build v2"}, 400) for value in (None, 7, "")],
])
def test_requirement_refusal_never_changes_task_or_history(tmp_path, monkeypatch, state, body, code):
    async def run(pool):
        await _task(pool, state)
        before = await tasks.get_task("task-a", pool=pool)
        async with _controls(tmp_path, planner=True) as (_, bus, post):
            status, answer = await post("/api/v1/tasks/requirement_update", {"task_id": "task-a", **body})
            assert status == code and answer["status"] == "error"
            assert await tasks.get_task("task-a", pool=pool) == before
            assert await task_changes.requirement_versions("task-a", pool=pool) == []
            assert await journal.list_entries("task-a", pool=pool) == []
            assert _messages(bus, "planner-task-a") == []
    run_db(run, monkeypatch, timeout=20)


def test_client_requirement_edit_waits_for_operator_and_is_audited(tmp_path, monkeypatch):
    async def run(pool):
        await _task(pool, "init")
        client, token = await api_clients.create("editor", pool=pool)
        async with _controls(tmp_path) as (_, bus, post):
            status, answer = await post("/api/v1/tasks/requirement_update",
                                       {"task_id": "task-a", "requirement": "Build v2"}, token=token)
            assert status == 202 and answer["status"] == "pending_operator" and answer["request_id"].startswith("cr-")
            assert await task_changes.requirement_versions("task-a", pool=pool) == []
            assert (await tasks.get_task("task-a", pool=pool))["requirement"] == "build calc"
            rows = await pool.fetch("SELECT client_id, status, confirmation_id FROM manager_actions")
            assert [(r["client_id"], r["status"], r["confirmation_id"]) for r in rows] == [
                (client["id"], "needs_confirmation", answer["request_id"])]
            assert _messages(bus) == []
    run_db(run, monkeypatch, timeout=20)


@pytest.mark.parametrize("expected", [1, None])
@pytest.mark.parametrize("state", ["draft", "init"])
def test_requirement_version_precondition_and_stale_write(tmp_path, monkeypatch, expected, state):
    async def run(pool):
        await _task(pool, state)
        async with _controls(tmp_path, planner=True) as (_, bus, post):
            before = await tasks.get_task("task-a", pool=pool)
            status, answer = await post("/api/v1/tasks/requirement_update",
                {"task_id": "task-a", "requirement": "Not saved", "expected_version": 0})
            assert status == 409 and answer["error"]["code"] == "requirement_changed", answer
            assert answer["error"]["details"] == {"current_version": 1}
            assert await tasks.get_task("task-a", pool=pool) == before
            assert await task_changes.requirement_versions("task-a", pool=pool) == []
            assert _messages(bus, "planner-task-a") == []
            body = {"task_id": "task-a", "requirement": "Build v2"}
            if expected is not None:
                body["expected_version"] = expected
            status, answer = await post("/api/v1/tasks/requirement_update", body)
            assert status == 200 and answer["result"]["version"] == 2
            _messages(bus, "planner-task-a")
            before = await tasks.get_task("task-a", pool=pool)
            versions = await task_changes.requirement_versions("task-a", pool=pool)
            assert before["requirement"] == "Build v2"
            assert [(v["version"], v["text"]) for v in versions] == [(1, "build calc"), (2, "Build v2")]
            # Even an identical text with an obsolete version is a stale write.
            for text in ("Build v2", "Build v3"):
                status, answer = await post("/api/v1/tasks/requirement_update",
                    {"task_id": "task-a", "requirement": text, "expected_version": 1})
                assert status == 409 and answer["error"]["code"] == "requirement_changed", answer
                assert answer["error"]["details"] == {"current_version": 2}
                assert await tasks.get_task("task-a", pool=pool) == before
                assert await task_changes.requirement_versions("task-a", pool=pool) == versions
                assert _messages(bus, "planner-task-a") == []
            status, answer = await post("/api/v1/tasks/requirement_update",
                {"task_id": "task-a", "requirement": "Build v3", "expected_version": 2})
            assert status == 200 and answer["result"]["version"] == 3
            assert (await tasks.get_task("task-a", pool=pool))["requirement"] == "Build v3"
            assert [(v["version"], v["text"]) for v in await task_changes.requirement_versions("task-a", pool=pool)] == [
                (1, "build calc"), (2, "Build v2"), (3, "Build v3")]
    run_db(run, monkeypatch, timeout=20)


def test_concurrent_requirement_writers_only_one_wins(tmp_path, monkeypatch):
    async def run(pool):
        await _task(pool, "draft")
        async with _controls(tmp_path, planner=True) as (_, bus, post):
            # Hold the existing task lock until both HTTP writers have reached the DB write.
            reached = asyncio.Event()
            count = 0
            original = task_changes.edit_requirement

            async def write(*args, **kwargs):
                nonlocal count
                count += 1
                if count == 2:
                    reached.set()
                return await original(*args, **kwargs)

            monkeypatch.setattr(task_changes, "edit_requirement", write)
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.fetchrow("SELECT id FROM tasks WHERE id = 'task-a' FOR UPDATE")
                    writers = [asyncio.create_task(post("/api/v1/tasks/requirement_update",
                        {"task_id": "task-a", "requirement": text, "expected_version": 1}))
                        for text in ("build calc\n\nA", "build calc\n\nB")]
                    await asyncio.wait_for(reached.wait(), 5)
            answers = await asyncio.gather(*writers)
            assert sorted(status for status, _ in answers) == [200, 409], answers
            winner = next(answer["result"] for status, answer in answers if status == 200)
            loser = next(answer["error"] for status, answer in answers if status == 409)
            assert loser["code"] == "requirement_changed" and loser["details"] == {"current_version": 2}
            assert (await tasks.get_task("task-a", pool=pool))["requirement"] == winner["requirement"]
            assert [(v["version"], v["text"]) for v in await task_changes.requirement_versions("task-a", pool=pool)] == [
                (1, "build calc"), (2, winner["requirement"])]
            assert len(_messages(bus, "planner-task-a")) == 1
    run_db(run, monkeypatch, timeout=20)
