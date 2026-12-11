"""The dashboard's overview, the Tasks page's group filter and the status counts against a real PostgreSQL.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database. Each
test works in a new schema of its own, dropped afterwards.
"""

from __future__ import annotations

import json
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.db_support import DSN, run_db
from looper.agents.agent_settings import AgentType

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


class _Writer:
    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        pass


def _server(**parts: Any) -> Any:
    from looper.agents.http_server import AgentHTTPServer
    from looper.agents.tiers.task import TaskRouter

    supervisor = parts.pop("supervisor", SimpleNamespace(agent_status=lambda: {}))
    return AgentHTTPServer(web_adapter=SimpleNamespace(healthcheck=lambda: {
                               "channel": "web", "healthy": True, "active_sse_streams": 0}), supervisor=supervisor,
                           task_router=parts.pop("task_router", TaskRouter(runtime_root=Path(tempfile.mkdtemp()))),
                           **parts)


async def _get(server: Any, path: str, query: dict[str, Any] | None = None) -> tuple[int, Any]:
    if path in {"/api/v1/tasks/detail", "/api/v1/tasks/page"}:
        from tests.db_support import call_v1
        return await call_v1(server, path, query or {})
    writer = _Writer()
    if path in ("/api/v1/system/overview", "/api/v1/project_admin/list"):
        from looper.agents.api_v1 import OPERATOR

        await server._handle_v1("POST", path, {}, {}, b"{}", writer, OPERATOR)
    else:
        await server._route_api("GET", path, query or {}, b"", writer)
    head, _, payload = writer.data.partition(b"\r\n\r\n")
    answer = json.loads(payload)
    return int(head.split()[1]), answer["result"] if path in ("/api/v1/system/overview", "/api/v1/project_admin/list") else answer


async def _tasks(pool: Any, project_id: str, status: str, count: int) -> None:
    await pool.executemany(
        "INSERT INTO tasks (id, requirement, project_id, status) VALUES ($1, $2, $3, $4)",
        [(f"task-{uuid.uuid4().hex[:12]}", f"{status} work", project_id, status) for _ in range(count)],
    )


def test_every_task_is_counted_by_group_and_the_tasks_page_lists_a_group(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.db import projects

    async def test(pool: Any) -> None:
        a = await projects.create_project(name="alpha", pool=pool)
        b = await projects.create_project(name="beta", pool=pool)
        # More than the 200 rows the status count used to read, in every group and one unknown status.
        await _tasks(pool, a["id"], "completed", 205)
        for status, count in (("executing", 2), ("planning", 1), ("verifying", 1), ("assigned", 1), ("pending", 2),
                              ("init", 3), ("failed", 1), ("stopped", 1), ("cancelled", 1), ("archived", 1)):
            await _tasks(pool, b["id"], status, count)
        total = await pool.fetchval("SELECT count(*) FROM tasks")

        status, body = await _get(_server(), "/api/v1/system/overview")
        assert status == 200
        # A started task whose Planner is starting (pending) is in progress: no task waits for room any more.
        assert body["tasks"] == {"needs_you": 0, "in_progress": 7, "ready": 3, "attention": 2, "completed": 205,
                                 "cancelled": 1, "other": 1, "total": total, "other_statuses": {"archived": 1}}
        # The CLI's status line reads the same counts.
        from looper.agents import api_v1

        writer = _Writer()
        await _server()._handle_v1("POST", "/api/v1/system/status", {}, {}, b"{}", writer, api_v1.OPERATOR)
        body = json.loads(writer.data.partition(b"\r\n\r\n")[2])["result"]
        assert body["tasks"] == {"total": total, "running": 7, "completed": 205}

        for group, statuses in (("attention", {"failed", "stopped"}), ("in_progress",
                                {"executing", "planning", "verifying", "assigned", "pending"}), ("other", {"archived"})):
            status, body = await _get(_server(), "/api/v1/tasks/page", {"group": group})
            assert status == 200
            assert {t["status"] for t in body["tasks"]} == statuses
        status, body = await _get(_server(), "/api/v1/tasks/page", {"group": "completed", "project_id": b["id"]})
        assert body["tasks"] == []
        for unknown in ("busy", "queued"):
            status, body = await _get(_server(), "/api/v1/tasks/page", {"group": unknown})
            assert status == 400 and body["error"] == "the request does not match the declared schema"

    run_db(test, monkeypatch)


def test_enabled_manager_without_a_started_process_is_idle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents.bus import MessageBus
    from looper.agents.managers import ManagerFleet
    from looper.agents.ops.service import Platform
    from looper.agents.supervisor import AgentSupervisor
    from looper.agents.tiers.manager import ManagerConfig

    async def test(pool: Any) -> None:
        bus = MessageBus(tmp_path)
        supervisor = AgentSupervisor(bus, tmp_path)
        router = SimpleNamespace(running_planners=lambda: [])
        fleet = ManagerFleet(platform=Platform(bus=bus, task_router=router), supervisor=supervisor,
                             runtime_root=tmp_path, url="http://127.0.0.1:18768", config=ManagerConfig(),
                             broadcaster=None)
        try:
            await fleet.load()
            assert fleet.is_running("manager")
            assert not fleet.default.process_started
            assert not fleet.state("manager")["running"]
            status, body = await _get(_server(task_router=router, manager=fleet.default, managers=fleet),
                                      "/api/v1/system/overview")
            assert status == 200
            assert body["agents"]["manager"]["state"] == "idle"
            assert body["agents"]["managers"] == [{"agent_id": "manager", "name": fleet.default.name, "state": "idle"}]
        finally:
            await fleet.stop()

    run_db(test, monkeypatch, timeout=20)


def test_the_agents_running_now_and_each_active_projects_load(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.db import agent_setting_layers, projects

    async def test(pool: Any) -> None:
        a = await projects.create_project(name="alpha", pool=pool)
        b = await projects.create_project(name="beta", pool=pool)
        c = await projects.create_project(name="gamma", pool=pool)
        await projects.create_project(name="delta", pool=pool)  # no tasks
        await _tasks(pool, a["id"], "executing", 1)
        await _tasks(pool, b["id"], "init", 1)
        await _tasks(pool, c["id"], "completed", 4)
        await agent_setting_layers.put_layer("role", "worker", None, {"max_concurrency": 2}, pool=pool)

        now = datetime.now(timezone.utc)
        router = SimpleNamespace(running_planners=lambda: [
            {"task_id": "task-a1", "planner_id": "planner-task-a1", "requirement": "build it", "name": "建解析器",
             "status": "running", "project_id": a["id"]}])
        run = {"task_id": "task-a1", "step_id": "step-1", "instruction": "write the parser", "project_id": a["id"]}
        # worker-2 and reviewer-1 run as roles the task's Planner defined (WorkerPool.runs gives what the dispatch
        # carried); worker-1 is a built-in Worker.
        pool_runs = [
            {**run, "agent_id": "worker-2", "role": "worker", "step": "tests", "state": "waiting", "since": now,
             "task_role": {"id": "fe_rd", "kind": "work", "version": 1, "role_prompt": "You build the web front end."}},
            {**run, "agent_id": "worker-1", "role": "worker", "step": "parser", "state": "running",
             "since": now - timedelta(minutes=12), "task_role": None},
            {**run, "agent_id": "reviewer-1", "role": "reviewer", "step": "parser", "state": "running", "since": now,
             "task_role": {"id": "security_review", "kind": "review", "version": 3, "role_prompt": "You check it."}},
        ]
        down = {"healthy": False, "state": "restarting", "up": False, "restart_count": 2,
                "last_crash_at": "2026-10-15T12:00:00+00:00", "next_restart_at": "2026-10-15T12:00:04+00:00",
                "agent_type": "worker"}
        looping = {**down, "state": "crash_looping", "up": True, "restart_count": 3, "next_restart_at": None,
                   "agent_type": "task_router"}
        supervisor = SimpleNamespace(agent_status=lambda: {
            "manager": {"healthy": True, "state": "running", "up": True, "restart_count": 0, "last_crash_at": None,
                        "next_restart_at": None, "agent_type": "manager"},
            "worker-pool": down, "task-router": looping})
        server = _server(task_router=router, worker_pool=SimpleNamespace(runs=lambda: pool_runs),
                         manager=SimpleNamespace(agent_id="manager", busy=True), supervisor=supervisor)

        status, body = await _get(server, "/api/v1/system/overview")
        assert status == 200
        from looper import __version__
        assert body["version"] == __version__
        agents = body["agents"]
        assert agents["manager"] == {"agent_id": "manager", "state": "busy"}
        assert [(p["agent_id"], p["project_name"], p["requirement"], p["name"]) for p in agents["planners"]] == [
            ("planner-task-a1", "alpha", "build it", "建解析器")]
        # Running ones first, each with how long it has been in its state.
        assert [(w["agent_id"], w["state"], w["step"]) for w in agents["workers"]] == [
            ("worker-1", "running", "parser"), ("worker-2", "waiting", "tests")]
        assert 720 <= agents["workers"][0]["elapsed_seconds"] < 780
        assert [r["agent_id"] for r in agents["reviewers"]] == ["reviewer-1"]
        # A run as a role names it; a built-in run is as before.
        assert agents["workers"][1]["task_role"] == {"id": "fe_rd", "kind": "work", "version": 1}
        assert agents["reviewers"][0]["task_role"] == {"id": "security_review", "kind": "review", "version": 3}
        assert "task_role" not in agents["workers"][0]
        # Only the projects with a task in progress or ready, each with what runs and waits there; a project has no
        # limits (a waiting run waits for its task's).
        assert body["projects"] == [
            {"project_id": a["id"], "name": "alpha", "tasks": {"running": 1, "ready": 0},
             "workers": {"running": 1, "waiting": 1}, "reviewers": {"running": 1, "waiting": 0}},
            {"project_id": b["id"], "name": "beta", "tasks": {"running": 0, "ready": 1},
             "workers": {"running": 0, "waiting": 0}, "reviewers": {"running": 0, "waiting": 0}},
        ]
        assert body["idle_projects"] == 2
        # The Manager's looper_overview, which it answers a chat's "what is running" from, names the role too.
        from looper.agents.ops import Call, Turn
        from looper.agents.ops.tasks import _overview
        view = await _overview(Call({}, Turn(None, None), SimpleNamespace(
            task_router=router, worker_pool=SimpleNamespace(runs=lambda: pool_runs), manager=None,
            supervisor=supervisor)))
        assert [(r["role"], r.get("task_role"), r["step"]) for r in view["step_runs"]] == [
            ("worker", None, "parser"), ("worker", "fe_rd", "tests"), ("reviewer", "security_review", "parser")]
        # The components not simply running: one waiting to restart, one crash-looping though up now.
        assert body["health"] == {"unhealthy": [
            {"name": "worker-pool", **{k: down[k] for k in ("state", "up", "restart_count", "last_crash_at",
                                                            "next_restart_at")}},
            {"name": "task-router", **{k: looping[k] for k in ("state", "up", "restart_count", "last_crash_at",
                                                              "next_restart_at")}},
        ]}

        # Without a Manager, a router or a pool to ask, nothing runs.
        status, body = await _get(_server(), "/api/v1/system/overview")
        assert body["agents"] == {"manager": None, "planners": [], "workers": [], "reviewers": []}
        assert [p["name"] for p in body["projects"]] == ["alpha", "beta"]

    run_db(test, monkeypatch)


@pytest.mark.parametrize("model_metadata", [False, True])
def test_todays_spend_keeps_money_apart_from_the_subscription_equivalent(
    monkeypatch: pytest.MonkeyPatch, model_metadata: bool, fixed_clock,
) -> None:
    from looper.agents.agent_settings import AgentSettings, Launch
    from looper.agents.overview import local_midnight
    from looper.agents.profile_registry import builtin_resolved_profile
    from looper.db import llm_records

    async def test(pool: Any) -> None:
        async def record(auth: str | None, source: str | None, cost: float | None, *,
                         status: str = "completed", at: datetime | None = None) -> None:
            metadata = {"profile": {"provider": {"auth": auth}}} if auth else {"accounting_basis": "subscription_equivalent"}
            if model_metadata:
                snapshot = Launch(AgentSettings(profile=builtin_resolved_profile()), role=AgentType.TASK_MANAGER, use_id="task_manager").record()
                metadata.update({k: snapshot[k] for k in ("llm_model", "pricing")})
            record_id = await llm_records.start_record(
                agent_id="worker-1", task_id="task-1", pool=pool,
                metadata=metadata or None)
            if status != "running":
                await llm_records.finish_record(record_id, status=status, cost_usd=cost, cost_source=source, pool=pool)
            at = at if at is not None else fixed_clock()
            await pool.execute("UPDATE llm_records SET created_at = $2 WHERE id = $1", record_id, at)

        await record("oauth", "runtime", 1.0)  # Claude Code's login
        await record("oauth", "provider_price", 0.5)  # Codex's login, at the built-in prices
        await record(None, "runtime", 0.25)  # a run from before Agent Profiles: Claude Code's login
        await record("api_key", "runtime", 0.2)  # Anthropic's API
        await record("api_key", "provider_price", 0.1)  # canonical profile evidence
        await record("api_key", "provider_price", None)  # ended without a cost
        await record("api_key", None, None, status="running")
        await record("api_key", "provider_price", 9.0, at=local_midnight() - timedelta(minutes=1))  # yesterday

        status, body = await _get(_server(), "/api/v1/system/overview")
        spend = body["spend_today"]
        assert datetime.fromisoformat(spend["since"]) == local_midnight()
        assert spend["provider_priced_usd"] == pytest.approx(0.3)
        assert spend["equivalent_usd"] == pytest.approx(1.75)
        assert (spend["runs"], spend["running"], spend["unpriced_runs"]) == (7, 1, 1)

    run_db(test, monkeypatch)


def test_runs_a_previous_server_left_running_end_at_startup_and_count_as_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At startup every record a previous server left ``running`` ends ``interrupted``, once: a second start changes
    nothing. The task's cost and today's spend then count no run as running, keep what an interrupted run cost and
    count the ones without a cost as unpriced."""
    from looper.db import llm_records, projects, tasks

    async def test(pool: Any) -> None:
        project = await projects.create_project(name="alpha", pool=pool)
        await tasks.create_task(task_id="task-a", requirement="build it", project_id=project["id"], pool=pool)

        async def run(agent_id: str, status: str, cost: float | None = None) -> int:
            record_id = await llm_records.start_record(agent_id=agent_id, task_id="task-a", pool=pool)
            if status != "running":
                await llm_records.finish_record(record_id, status=status, cost_usd=cost, pool=pool)
            return record_id

        await run("planner-task-a", "completed", 0.25)
        await run("worker-1", "interrupted", 0.1)  # stopped mid-run, with what its requests cost
        left = [await run("worker-2", "running"), await run("planner-task-a", "running")]  # the server was killed
        await llm_records.touch_record(left[0], pool=pool)  # it wrote output; the other never did
        server = _server()
        assert (await _get(server, "/api/v1/tasks/detail", {"task_id": "task-a"}))[1]["cost"]["running"] == 2

        assert await llm_records.end_unfinished_records(pool=pool) == 2
        ended = [await llm_records.get_record(record_id, pool=pool) for record_id in left]
        assert [(r["status"], bool(r["error"])) for r in ended] == [("interrupted", True)] * 2
        # Each ended at its last output, as far as is known, or at its start without one.
        assert [r["finished_at"] for r in ended] == [ended[0]["last_output_at"], ended[1]["created_at"]]
        assert await llm_records.end_unfinished_records(pool=pool) == 0
        assert [await llm_records.get_record(record_id, pool=pool) for record_id in left] == ended

        status, detail = await _get(server, "/api/v1/tasks/detail", {"task_id": "task-a"})
        cost = detail["cost"]
        assert (status, cost["runs"], cost["running"], cost["unpriced_runs"]) == (200, 4, 0, 2)
        assert cost["cost_usd"] == pytest.approx(0.35)
        status, body = await _get(server, "/api/v1/system/overview")
        spend = body["spend_today"]
        assert (status, spend["runs"], spend["running"], spend["unpriced_runs"]) == (200, 4, 0, 2)
        assert spend["provider_priced_usd"] + spend["equivalent_usd"] == pytest.approx(0.35)

    run_db(test, monkeypatch)


def test_a_planning_or_verifying_task_is_active_for_the_sidebar_and_the_delete_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.db import projects

    async def test(pool: Any) -> None:
        project = await projects.create_project(name="alpha", pool=pool)
        for status in ("planning", "verifying", "executing", "pending", "init", "completed"):
            await pool.execute("INSERT INTO tasks (id, requirement, project_id, status) VALUES ($1, 'x', $2, $1)",
                               status, project["id"])

        status, body = await _get(_server(), "/api/v1/project_admin/list")
        assert status == 200
        (listed,) = body["projects"]
        assert (listed["task_count"], listed["active_count"]) == (6, 4)
        status, body = await _get(_server(), "/api/v1/tasks/page", {})
        assert {t["task_id"]: t["group"] for t in body["tasks"]} == {
            "planning": "in_progress", "verifying": "in_progress", "executing": "in_progress", "pending": "in_progress",
            "init": "ready", "completed": "completed"}

        from looper.agents import api_v1
        from looper.agents.ops.clients import ClientOps
        from tests.test_continue_at_cap_db import _Writer, _call

        async def _raw_delete(server: AgentHTTPServer, task_id: str) -> tuple[int, dict[str, Any]]:
            writer = _Writer()
            server._client_ops = ClientOps(SimpleNamespace())
            await server._handle_v1("POST", "/api/v1/tasks/delete", {}, {},
                                    json.dumps({"task_id": task_id}).encode(), writer, api_v1.OPERATOR)
            head, _, payload = writer.data.partition(b"\r\n\r\n")
            return int(head.split()[1]), json.loads(payload)

        status, body = await _call(_server(), "POST", "/api/v1/tasks/delete", {"task_id": "planning"})
        assert status == 400 and "stop the task before deleting" in body["error"]
        raw_status, raw_body = await _raw_delete(_server(), "planning")
        assert raw_status == 400 and raw_body["error"]["code"] == "task_active"
        assert await pool.fetchval("SELECT count(*) FROM tasks WHERE id = 'planning'") == 1

        # A stopped task whose Planner is still tearing down (has_planner=True) is also refused with task_active.
        await pool.execute("INSERT INTO tasks (id, requirement, project_id, status) VALUES ('stopping-teardown', 'x', $1, 'stopped')",
                           project["id"])
        teardown_server = _server()
        teardown_server._task_router = SimpleNamespace(
            has_planner=lambda tid: tid == "stopping-teardown",
            forget_task=lambda _: None,
            list_planners=lambda: [],
        )
        raw_status, raw_body = await _raw_delete(teardown_server, "stopping-teardown")
        assert raw_status == 400 and raw_body["error"]["code"] == "task_active"
        assert await pool.fetchval("SELECT count(*) FROM tasks WHERE id = 'stopping-teardown'") == 1

    run_db(test, monkeypatch)


def test_a_tasks_name_is_its_title_else_its_goal_else_its_requirement(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        from looper.db import projects, tasks

        project = await projects.create_project(name="alpha", work_dir="/w", pool=pool)
        await tasks.create_task(task_id="task-titled", requirement="Write hello.py.", goal_id="hello",
                                project_id=project["id"], title="  写 hello\n脚本 ", pool=pool)
        await tasks.create_task(task_id="task-goal", requirement="Write hello.py.", goal_id="hello-world",
                                project_id=project["id"], pool=pool)
        await tasks.create_task(task_id="task-plain", requirement="  Write hello.py.\nThen test it.",
                                project_id=project["id"], pool=pool)
        server = _server()
        status, body = await _get(server, "/api/v1/tasks/page", {})
        assert status == 200
        assert {t["task_id"]: t["name"] for t in body["tasks"]} == {
            "task-titled": "写 hello 脚本", "task-goal": "hello-world", "task-plain": "Write hello.py."}
        status, detail = await _get(server, "/api/v1/tasks/detail", {"task_id": "task-titled"})
        assert (status, detail["name"], detail["requirement"]) == (200, "写 hello 脚本", "Write hello.py.")
        assert await pool.fetchval("SELECT title FROM tasks WHERE id = 'task-titled'") == "写 hello 脚本"

    run_db(test, monkeypatch)


def test_the_tasks_list_pages_newest_first_under_its_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.db import projects

    async def test(pool: Any) -> None:
        a = await projects.create_project(name="alpha", pool=pool)
        b = await projects.create_project(name="beta", pool=pool)
        start = datetime.now(timezone.utc) - timedelta(days=1)
        # 120 tasks a minute apart, oldest first: alternately alpha's and beta's, every third failed.
        rows = [(f"task-{i:04d}", a["id"] if i % 2 == 0 else b["id"], "failed" if i % 3 == 0 else "completed",
                 start + timedelta(minutes=i)) for i in range(120)]
        # Three more created at the same moment: the id breaks the tie, so none is lost or listed twice.
        rows += [(f"task-tie{i}", b["id"], "completed", start + timedelta(minutes=200)) for i in range(3)]
        await pool.executemany(
            "INSERT INTO tasks (id, requirement, project_id, status, created_at) VALUES ($1, 'work', $2, $3, $4)", rows)
        newest_first = [row for row in sorted(rows, key=lambda r: (r[3], r[0]), reverse=True)]
        server = _server()

        async def every_page(limit: int = 50, **query: str) -> tuple[list[str], int, dict[str, int]]:
            ids: list[str] = []
            before, pages = None, 0
            while True:
                status, body = await _get(server, "/api/v1/tasks/page", {
                    **query, "limit": limit, **({"before": before} if before else {})})
                assert status == 200, body
                ids += [t["task_id"] for t in body["tasks"]]
                pages += 1
                before = body["next_before"]
                if before is None:
                    return ids, pages, body["counts"]

        everything, pages, counts = await every_page()
        assert (everything, pages) == ([r[0] for r in newest_first], 3)
        assert counts == {"completed": 83, "failed": 40}
        # The default page is 50, the newest.
        status, body = await _get(server, "/api/v1/tasks/page", {})
        assert [t["task_id"] for t in body["tasks"]] == everything[:50] and body["next_before"] == everything[49]

        alpha_failed, _, counts = await every_page(limit=7, project_id=a["id"], status="failed")
        assert alpha_failed == [r[0] for r in newest_first if r[1] == a["id"] and r[2] == "failed"]
        assert counts == {"completed": 40, "failed": 20}  # the project's, whatever the status filter
        beta_attention, _, counts = await every_page(limit=9, project_id=b["id"], group="attention")
        assert beta_attention == [r[0] for r in newest_first if r[1] == b["id"] and r[2] == "failed"]
        assert counts == {"failed": 20}
        ties, _, _ = await every_page(limit=1, project_id=b["id"], status="completed")
        assert len(ties) == len(set(ties)) == 43 and ties[:3] == ["task-tie2", "task-tie1", "task-tie0"]

        for query, says in [({"limit": 0}, "declared schema"),
                            ({"limit": 201}, "declared schema"), ({"status": "busy"}, "declared schema"),
                            ({"before": "task-nope"}, "before must be a task id")]:
            status, body = await _get(server, "/api/v1/tasks/page", query)
            assert status == 400 and says in body["error"], body

    run_db(test, monkeypatch)


def test_another_task_running_in_a_directory_is_found_and_an_ended_one_or_itself_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.db import projects, tasks as db_tasks

    async def test(pool: Any) -> None:
        project = await projects.create_project(name="alpha", pool=pool)
        rows = [("task-self", "/w/a", "executing"), ("task-done", "/w/a", "completed"), ("task-other", "/w/b", "running"),
                ("task-wait", "/w/c", "waiting_user"), ("task-waits", "/w/d", "waiting")]
        await pool.executemany("INSERT INTO tasks (id, requirement, work_dir, status, project_id) "
                               "VALUES ($1, 'r', $2, $3, $4)", [(*row, project["id"]) for row in rows])
        assert await db_tasks.others_active_in("/w/a", "task-self", pool=pool) is False  # itself, and one that ended
        assert await db_tasks.others_active_in("/w/b", "task-self", pool=pool) is True
        assert await db_tasks.others_active_in("/w/c", "task-self", pool=pool) is True  # waiting for its user
        assert await db_tasks.others_active_in("/w/d", "task-self", pool=pool) is True  # a wait holds it
        assert await db_tasks.others_active_in("/w/b", "task-other", pool=pool) is False

    run_db(test, monkeypatch)


def test_project_filters_bound_reads_and_keep_the_running_filter(monkeypatch):
    from looper.agents import projects as project_service
    from looper.db import llm_records, plans, projects, tasks, user_gates
    from tests.test_managers_schema_db import _manager
    from tests.test_user_gates_db import _gate, _gate_step

    async def test(pool):
        a = await projects.create_project(name="A", pool=pool)
        b = await projects.create_project(name="B", pool=pool)
        idle = await projects.create_project(name="Idle", pool=pool)
        await _manager(pool, "review")
        for task_id, project, owner, status in [
            ("task-a", a, "manager", "executing"), ("task-own", a, "manager-review", "init"),
            ("task-b", b, "manager-review", "planning"),
        ]:
            await tasks.create_task(task_id=task_id, requirement=task_id, project_id=project["id"],
                                    manager_id=owner, status=status, pool=pool)
            step_id = f"step-{task_id}"
            await plans.save(task_id, plan={"plan_id": f"plan-{task_id}", "status": "executing"},
                             steps=[_gate_step(step_id, status="waiting_user")],
                             gates=[_gate(step_id, state="open", opened_at=datetime.now(timezone.utc))], pool=pool)
            await llm_records.start_record(agent_id=f"planner-{task_id}", task_id=task_id, pool=pool)
        await llm_records.start_record(agent_id="manager-review", pool=pool)
        assert len(await tasks.list_tasks(pool=pool)) == 3
        assert len(await user_gates.open_gates(10, pool=pool)) == 3
        for ids, expected in [([a["id"]], {"task-a", "task-own"}), ([], set())]:
            assert {row["id"] for row in await tasks.list_tasks(project_ids=ids, pool=pool)} == expected
            assert sum((await tasks.count_by_status(project_ids=ids, pool=pool)).values()) == len(expected)
            counts = await tasks.status_counts(project_ids=ids, pool=pool)
            assert {row["project_id"] for row in counts} == set(ids)
            assert sum(row["count"] for row in counts) == len(expected)
            assert {row["task_id"] for row in await user_gates.open_gates(10, project_ids=ids, pool=pool)} == expected
            listed = await project_service.list_tasks_page(project_ids=ids, compact=True)
            assert {row["task_id"] for row in listed["tasks"]} == expected
            listed = await project_service.list_projects(project_ids=ids)
            assert {row["project_id"] for row in listed["projects"]} == set(ids)
            spend = await llm_records.spend_since(None, manager_id="manager-review", project_ids=ids, pool=pool)
            assert spend["runs"] == len(expected) + 1
        assert {row["id"] for row in await tasks.list_tasks(project_ids=[a["id"]], status="running", pool=pool)} == {"task-a"}
        assert await tasks.count_by_status(project_ids=[a["id"]], pool=pool) == {"running": 1, "init": 1}
        assert {row["id"] for row in await tasks.list_tasks(project_ids=[a["id"]], manager_id="manager-review", pool=pool)} == {"task-own"}
        rows = await tasks.status_counts(project_ids=[idle["id"]], pool=pool)
        assert len(rows) == 1 and rows[0]["status"] is None and rows[0]["count"] == 0
    run_db(test, monkeypatch, timeout=25)


@pytest.mark.parametrize("empty", [False, True])
def test_project_overview_keeps_cross_creator_planners_runs_and_own_health(monkeypatch, empty, fixed_clock):
    from looper.agents.overview import build_overview
    from looper.db import llm_records, projects, tasks
    from tests.test_managers_schema_db import _manager

    async def test(pool):
        a = await projects.create_project(name="A", pool=pool)
        b = await projects.create_project(name="B", pool=pool)
        await _manager(pool, "review")
        planners, runs = [], []
        for task_id, project, owner in [("task-a", a, "manager"), ("task-b", b, "manager-review")]:
            await tasks.create_task(task_id=task_id, requirement=task_id, project_id=project["id"],
                                    manager_id=owner, status="running", pool=pool)
            planners.append({"planner_id": f"planner-{task_id}", "task_id": task_id, "project_id": project["id"],
                             "requirement": task_id, "name": task_id})
            runs.append({"agent_id": f"worker-{task_id}", "task_id": task_id, "project_id": project["id"],
                         "role": "worker", "state": "running", "since": fixed_clock(),
                         "step": "work", "instruction": "work"})
            await llm_records.start_record(agent_id=f"planner-{task_id}", task_id=task_id, pool=pool)
        await llm_records.start_record(agent_id="manager-review", pool=pool)
        await pool.execute("UPDATE llm_records SET created_at=$1", fixed_clock())
        health = {"healthy": False, "state": "down", "up": False, "restart_count": 1,
                  "last_crash_at": None, "next_restart_at": None}
        overview = await build_overview(task_router=SimpleNamespace(running_planners=lambda: planners),
            worker_pool=SimpleNamespace(runs=lambda: runs), manager=SimpleNamespace(agent_id="manager-review", busy=False),
            supervisor=SimpleNamespace(agent_status=lambda: {"manager-review": health, "other": health}),
            manager_id="manager-review", project_ids=[] if empty else [a["id"]])
        assert overview["tasks"]["total"] == (0 if empty else 1)
        assert [p["task_id"] for p in overview["agents"]["planners"]] == ([] if empty else ["task-a"])
        assert [r["task_id"] for r in overview["agents"]["workers"]] == ([] if empty else ["task-a"])
        assert [p["project_id"] for p in overview["projects"]] == ([] if empty else [a["id"]])
        assert overview["spend_today"]["runs"] == (1 if empty else 2)
        assert [entry["name"] for entry in overview["health"]["unhealthy"]] == ["manager-review"]
        assert overview["schedules"]["total"] == 0
    run_db(test, monkeypatch, timeout=20)


def test_project_overview_moves_live_runs_with_the_tasks_current_project(monkeypatch):
    from looper.agents.overview import build_overview
    from looper.db import projects, tasks

    async def test(pool):
        a = await projects.create_project(name="A", pool=pool)
        b = await projects.create_project(name="B", pool=pool)
        await tasks.create_task(task_id="moving-task", requirement="work", title="Build parser", project_id=a["id"],
                                status="running", pool=pool)
        runs = [{"agent_id": f"{role}-moving", "task_id": "moving-task", "project_id": a["id"],
                 "role": role, "state": state, "since": datetime.now(timezone.utc),
                 "step": "work", "instruction": "work"}
                for role, state in (("worker", "running"), ("reviewer", "waiting"))]

        async def overview(project=None):
            if project is None:
                status, body = await _get(_server(
                    task_router=SimpleNamespace(running_planners=lambda: []),
                    worker_pool=SimpleNamespace(runs=lambda: runs)), "/api/v1/system/overview")
                assert status == 200
                return body
            return await build_overview(task_router=SimpleNamespace(running_planners=lambda: []),
                worker_pool=SimpleNamespace(runs=lambda: runs), manager=None,
                supervisor=SimpleNamespace(agent_status=lambda: {}), manager_id="manager",
                project_ids=[project["id"]])

        initial = await overview()
        for role in ("workers", "reviewers"):
            assert [(r["task_name"], r["project_name"]) for r in initial["agents"][role]] == [
                ("Build parser", "A")]
        await tasks.set_task_title("moving-task", "Check parser", pool=pool)
        await tasks.set_task_project("moving-task", b["id"], pool=pool)

        old = await overview(a)
        assert old["agents"]["workers"] == [] and old["agents"]["reviewers"] == []
        assert old["projects"] == []
        current = await overview()
        for role in ("workers", "reviewers"):
            assert [(r["task_id"], r["task_name"], r["project_id"], r["project_name"])
                    for r in current["agents"][role]] == [("moving-task", "Check parser", b["id"], "B")]
        assert current["projects"][0]["workers"] == {"running": 1, "waiting": 0}
        assert current["projects"][0]["reviewers"] == {"running": 0, "waiting": 1}
        assert all(r["project_id"] == a["id"] for r in runs)  # the pool's cached records stay untouched

    run_db(test, monkeypatch, timeout=20)
