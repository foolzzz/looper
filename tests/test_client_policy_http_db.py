"""``client_policy`` over HTTP: an API client works on its own tasks only, every other write needs the operator, an
upload is refused before its body is read, and the operator's identical requests are unchanged.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from looper.agents import api_v1
from looper.agents.bus import MessageBus
from looper.agents.message import channel_address
from looper.agents.ops import client_policy
from looper.agents.ops.clients import ClientOps
from looper.agents.ops.service import Platform
from looper.agents.tiers.task import TaskRouter
from looper.db import api_clients, projects, task_changes, tasks
from tests.db_support import DSN, run_db
from tests.test_api_v1_auth import _bearer, _send, _serving
from tests.test_operator_auth import TOKEN

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
MESSAGE = client_policy.MESSAGE
Never = client_policy.Never


@asynccontextmanager
async def _api(tmp_path, pool):
    view, token = await api_clients.create("policy", pool=pool)
    async with _serving(tmp_path) as server:
        bus = MessageBus(runtime_root=tmp_path)
        server._supervisor = SimpleNamespace(bus=bus)
        server._web_adapter = SimpleNamespace(_address=channel_address("web"))
        server._task_router = TaskRouter(runtime_root=tmp_path)
        server._client_ops = ClientOps(Platform(bus=bus, task_router=server._task_router, runtime_root=tmp_path))

        paths = {operation.operation_id: operation.path for operation in api_v1.operations()}

        async def call(action, body=None, *, client=False, session="policy"):
            status, _, answer = await _send(server, f"POST {paths[action]}",
                {**_bearer(token if client else TOKEN), "X-Looper-Session": session}, json.dumps(body or {}))
            return status, answer
        yield call, view["id"]


async def _seed(pool, client_id, work_dir):
    project = await projects.create_project(name="Example", work_dir=str(work_dir), pool=pool)
    await pool.execute("INSERT INTO schedules (id, project_id, name, cron, timezone, requirement) "
                       "VALUES ('sched-1', $1, 'nightly', '0 9 * * *', 'UTC', 'Check it')", project["id"])
    for task_id, owner, schedule_id in (("task-own", client_id, None), ("task-other", "client-other", None),
                                        ("task-operator", None, None), ("task-scheduled", None, "sched-1")):
        await tasks.create_task(task_id=task_id, requirement="build calc", project_id=project["id"], work_dir="/w",
                                status="stopped", client_id=owner, schedule_id=schedule_id, pool=pool)
    return project


async def _state(pool):
    rows = await pool.fetch("SELECT id, status, requirement, title, work_dir, client_id FROM tasks ORDER BY id")
    return ([dict(row) for row in rows],
            {row["id"]: await task_changes.supplements(row["id"], limit=10, pool=pool) for row in rows},
            await pool.fetchval("SELECT count(*) FROM task_user_gate_messages"),
            [dict(row) for row in await pool.fetch("SELECT id, name, background, description FROM projects")])


def _refused(status, answer, message=MESSAGE):
    assert (status, answer.get("error", {}).get("code"), answer.get("error", {}).get("message")) == (
        403, "forbidden", message), answer
    assert "confirmation_id" not in answer


# One row per own-task write path: (operation, body for a task id).
OWN_TASK_PATHS = [
    ("task_control.stop", lambda task_id: {"task_id": task_id}),
    ("task_control.restart", lambda task_id: {"task_id": task_id}),
    ("task_control.cancel", lambda task_id: {"task_id": task_id}),
    ("task_control.start", lambda task_id: {"task_id": task_id}),
    ("task_control.start_over", lambda task_id: {"task_id": task_id}),
    ("task_instruct", lambda task_id: {"task_id": task_id, "text": "also do this"}),
    ("gates.reply", lambda task_id: {"task_id": task_id, "gate": "g1", "text": "yes"}),
    ("gates.end", lambda task_id: {"task_id": task_id, "gate": "g1"}),
]


@pytest.mark.parametrize(("operation", "body"), OWN_TASK_PATHS, ids=[row[0] for row in OWN_TASK_PATHS])
def test_a_client_controls_instructs_and_answers_gates_of_its_own_tasks_only(tmp_path, monkeypatch, operation, body):
    async def run(pool):
        async with _api(tmp_path, pool) as (call, client_id):
            await _seed(pool, client_id, tmp_path)
            before = await _state(pool)
            for task_id in ("task-other", "task-operator", "task-scheduled", "no-such-task"):
                _refused(*await call(operation, body(task_id), client=True))
            assert await _state(pool) == before  # nothing changed, nothing pending
            status, answer = await call(operation, body("task-own"), client=True)  # its own: past the policy
            assert not (status == 403 and answer.get("error", {}).get("message") == MESSAGE), answer
            status, answer = await call(operation, body("task-operator"))  # the operator: unchanged
            assert not (status == 403 and answer.get("error", {}).get("message") == MESSAGE), answer

    run_db(run, monkeypatch, timeout=60)


def test_a_client_supplement_and_cancel_of_its_own_task_run(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as (call, client_id):
            await _seed(pool, client_id, tmp_path)
            await pool.execute("UPDATE tasks SET status = 'running' WHERE id = 'task-own'")
            status, answer = await call("task_instruct", {"task_id": "task-own", "text": "also do this"}, client=True)
            assert status == 200 and answer["status"] == "ok", answer
            assert len(await task_changes.supplements("task-own", limit=10, pool=pool)) == 1
            status, answer = await call("task_control.cancel", {"task_id": "task-own"}, client=True)
            assert answer["status"] == "needs_confirmation", answer
            status, answer = await call("confirm", {"confirmation_id": answer["confirmation_id"]}, client=True)
            assert answer["status"] == "ok" and answer["result"]["cancelled"] is True, answer  # sent to its router

    run_db(run, monkeypatch, timeout=60)


def test_a_client_creates_a_task_only_from_its_own_input_in_an_existing_project(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as (call, client_id):
            project = await _seed(pool, client_id, tmp_path)
            before = await _state(pool)
            for operation, body in (
                    ("tasks.create", {"requirement": "r", "project": {"name": "Another", "work_dir": "/a",
                                                                       "background": "b"}}),
                    ("tasks.create", {"requirement": "r", "project_id": project["id"],
                                      "profile_overrides": {"worker": "agent-sonnet"}}),
                    ("tasks.create", {"requirement": "r", "project_id": project["id"], "config": {}}),
                    ("task_create", {"requirement": "r", "title": "t", "project": "No such project",
                                     "work_dir": str(tmp_path)}),
                    ("task_create", {"requirement": "r", "title": "t", "project": "Example",
                                     "profiles": {"worker": "agent-sonnet"}}),
                    ("task_create", {"requirement": "r", "title": "t", "project": "Example",
                                     "work_dir": str(tmp_path)}),
                    ("task_create", {"requirement": "r", "title": "t"}),
                    ("tasks.create", {"requirement": "r", "project_id": project["id"], "work_dir": str(tmp_path)}),
                    ("tasks.create", {"requirement": "r", "project_id": "no-such-project"})):
                _refused(*await call(operation, body, client=True))
            # a field that is never for clients refuses the whole call, naming its class
            _refused(*await call("tasks.create", {"requirement": "r", "project": {
                "name": "Another", "work_dir": "/a", "wait_commands": [{"name": "w", "command": "true"}]}},
                client=True), client_policy.never_message(Never.COMMAND))
            assert await _state(pool) == before
            status, answer = await call("tasks.create", {"requirement": "r", "project_id": project["id"]},
                                        client=True)
            assert status == 200, answer
            status, answer = await call("task_create", {"requirement": "r", "title": "t", "project": "Example"},
                                        client=True)
            assert status == 200 and answer["status"] == "ok", answer
            created = await pool.fetch("SELECT client_id FROM tasks WHERE id NOT IN "
                                       "('task-own', 'task-other', 'task-operator', 'task-scheduled')")
            assert [row["client_id"] for row in created] == [client_id, client_id]

    run_db(run, monkeypatch, timeout=60)


def test_a_clients_task_create_accepts_start_false_and_leaves_the_task_ready(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as (call, client_id):
            await _seed(pool, client_id, tmp_path)
            existing = await pool.fetchval("SELECT count(*) FROM tasks")
            # start=false is the default for a client-created task: accepted as a no-op, created and not started
            status, answer = await call("task_create", {"requirement": "r", "title": "t", "project": "Example",
                                                        "start": False}, client=True)
            assert status == 200 and answer["status"] == "ok" and answer["result"]["status"] == "ready", answer
            ready_with_false = answer["result"]["task_id"]
            # omitting start behaves identically
            status, answer = await call("task_create", {"requirement": "r2", "title": "t2", "project": "Example"},
                                        client=True)
            assert status == 200 and answer["result"]["status"] == "ready", answer
            ready_without = answer["result"]["task_id"]
            rows = await pool.fetch("SELECT id, status, client_id FROM tasks WHERE id = ANY($1)",
                                    [ready_with_false, ready_without])
            assert {row["status"] for row in rows} == {tasks.READY}  # persisted ready, never started
            assert {row["client_id"] for row in rows} == {client_id}
            # start=true keeps its current behaviour for a client: refused before anything is created
            _refused(*await call("task_create", {"requirement": "r3", "title": "t3", "project": "Example",
                                                 "start": True}, client=True))
            # only the typed boolean False is a no-op
            _refused(*await call("task_create", {"requirement": "r4", "title": "t4", "project": "Example",
                                                 "start": "false"}, client=True))
            # the no-op does not carry an unrelated field through
            _refused(*await call("task_create", {"requirement": "r5", "title": "t5", "project": "Example",
                                                 "start": False, "work_dir": str(tmp_path)}, client=True))
            assert await pool.fetchval("SELECT count(*) FROM tasks") == existing + 2
            # the operator is unaffected: creating and starting in one call is not the policy's refusal
            status, answer = await call("task_create", {"requirement": "r6", "title": "t6", "project": "Example",
                                                        "start": True})
            assert not (status == 403 and answer.get("error", {}).get("message") == MESSAGE), answer
            assert status == 200 and answer["result"]["status"] == "started", answer

    run_db(run, monkeypatch, timeout=60)


# A sample of each refused class, with the operator's identical request: (operation, body, the refusal).
REFUSED_SAMPLES = [
    ("project_admin.update", lambda project: {"project_id": project["id"], "fields": {"description": "d"}}, None),
    ("task_update", lambda project: {"task_id": "task-own", "title": "renamed"}, None),
    ("tasks.configure", lambda project: {"task_id": "task-own", "work_dir": "/elsewhere"}, None),
    ("schedule_admin.reset_cursor", lambda project: {"schedule_id": "sched-1"}, None),
    # never for clients: the refusal names what the call changes
    ("workspaces.discard", lambda project: {"task_id": "task-own"}, Never.WORKSPACE_DISCARD),
    ("schedule_admin.reset_cursor", lambda project: {"schedule_id": "sched-1", "after": "2026-01-01T00:00:00Z"},
     Never.SCHEDULE_CURSOR),
    ("concurrency", lambda project: {"max_workers": 2}, Never.CONCURRENCY),
    ("providers.register", lambda project: {"name": "synthetic", "base_url": "http://127.0.0.1:9"}, Never.PROVIDER),
    # the configuration export and import and the system check, over /api/v1, are operator-only operations: an API
    # client gets "operator identity is required" before this table is asked (tests/test_api_v1_cli_ops.py)
    # a requestable change carrying a never-for-clients field, in the real nested shape: refused whole
    ("profiles.update", lambda project: {"profile_id": "agent-sonnet", "fields": {"custom_prompt": "c",
                                                                                  "model_id": "m"}},
     Never.MODEL_ROUTING),
    ("agent_settings.update_role", lambda project: {"role": "worker", "values": {"harness_prompt": "h",
                                                                                 "env": {"A": "b"}}},
     Never.ENVIRONMENT),
    ("schedule_admin.update", lambda project: {"schedule_id": "sched-1", "fields": {"requirement": "r",
                                                                                    "command": "true"}},
     Never.COMMAND),
    ("project_admin.update", lambda project: {"project_id": project["id"], "fields": {
        "background": "b", "wait_commands": [{"name": "w", "command": "true"}]}}, Never.COMMAND),
]


@pytest.mark.parametrize(("operation", "body", "never"), REFUSED_SAMPLES,
                         ids=[f"{row[0]}-{row[2].name if row[2] else 'operator'}" for row in REFUSED_SAMPLES])
def test_a_clients_other_writes_are_refused_and_the_operators_are_not(tmp_path, monkeypatch, operation, body, never):
    async def run(pool):
        async with _api(tmp_path, pool) as (call, client_id):
            project = await _seed(pool, client_id, tmp_path)
            before = await _state(pool)
            message = client_policy.never_message(never) if never else MESSAGE
            assert never is None or never.value in message
            _refused(*await call(operation, body(project), client=True), message)
            assert await _state(pool) == before
            rows = await pool.fetch("SELECT tool, status, error_code, client_id, arguments FROM manager_actions")
            assert [(r["tool"], r["status"], r["error_code"], r["client_id"]) for r in rows] == [
                (operation, "error", "forbidden", client_id)]  # the trail keeps the refusal, by argument name only
            assert set(json.loads(rows[0]["arguments"]).values()) <= {None}
            status, answer = await call(operation, body(project))
            assert not (status == 403 and answer.get("error", {}).get("message") == message), answer

    run_db(run, monkeypatch, timeout=60)


def test_a_clients_reads_and_allowlisted_writes_are_unchanged(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as (call, client_id):
            await _seed(pool, client_id, tmp_path)
            for operation, body in (("project_admin.list", {}), ("tasks.detail", {"task_id": "task-operator"}),
                                    ("runtimes.probe", {"runtime_id": "no-such-runtime"}),
                                    ("schedule_admin.reset_planner_session", {"schedule_id": "no-such-schedule"})):
                status, answer = await call(operation, body, client=True)
                assert not (status == 403 and answer.get("error", {}).get("message") == MESSAGE), (operation, answer)

    run_db(run, monkeypatch, timeout=60)


def test_a_clients_configuration_upload_is_refused_before_its_body_is_read(tmp_path, monkeypatch):
    from looper.agents.v1_domains import configuration

    received = []

    async def receive(server, reader, length, principal, headers):
        received.append(principal.kind)
        return api_v1.OK, {"status": "ok", "result": {}}

    monkeypatch.setattr(configuration, "receive", receive)

    async def run(pool):
        _, token = await api_clients.create("uploader", pool=pool)
        async with _serving(tmp_path) as server:
            document = json.dumps({"format": "looper-config/v4"})
            headers = {"Content-Type": "application/json", "X-Looper-Session": "policy"}
            status, _, answer = await _send(server, "POST /api/v1/config/import_upload",
                                            {**_bearer(token), **headers}, document)
            _refused(status, answer, "operator identity is required")
            assert received == []
            status, _, answer = await _send(server, "POST /api/v1/config/import_upload",
                                            {**_bearer(TOKEN), **headers}, document)
            assert status == 200 and received == ["operator"], answer

    run_db(run, monkeypatch, timeout=60)


def test_a_clients_catalog_upload_is_refused_by_the_policy_before_the_catalog_sees_it(tmp_path, monkeypatch):
    from looper.agents import catalog_sources

    seen = []

    async def upload(data):
        seen.append(sorted(data))
        return {"item": {}, "skipped": []}

    monkeypatch.setattr(catalog_sources, "upload", upload)
    body = {"filename": "SKILL.md", "content_base64": "IyBFeGFtcGxlCg==", "name": "uploaded-example"}

    async def run(pool):
        async with _api(tmp_path, pool) as (call, _client_id):
            status, answer = await call("catalog_sources.upload", body, client=True)
            _refused(status, answer)
            assert seen == []  # the handler never ran: refused by the policy, not by the handler's own checks
            status, answer = await call("catalog_sources.upload", body)
            assert status == 200 and seen == [sorted(body)], (status, answer)

    run_db(run, monkeypatch, timeout=60)


@pytest.mark.parametrize("action", ["create", "update", "delete", "copy", "switch", "save_current"])
def test_model_mode_writes_are_operator_only(tmp_path, monkeypatch, action):
    async def check(pool):
        async with _api(tmp_path, pool) as (call, _):
            status, answer = await call(f"model_modes.{action}", client=True)
            _refused(status, answer, "operator identity is required")
    run_db(check, monkeypatch)
