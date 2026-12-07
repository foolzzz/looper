"""The projects API and creating a task in a project, with the database stubbed.

Every task belongs to one project. A task's work directory is the one given,
else its project's default; with neither the request is refused.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from looper.agents import api_v1
from looper.agents.ops.clients import ClientOps
from looper.agents.http_server import AgentHTTPServer
from looper.agents.tiers.task import Task, TaskRouter
from looper.agents.message import channel_address
from looper.db import connection as db_connection, llm_records as db_llm_records, projects as db_projects, tasks as db_tasks

ACTIVE = ("pending", "assigned", "running", "executing")
NOW = datetime(2026, 10, 1, tzinfo=timezone.utc)


class _Store:
    """An in-memory stand-in for the projects and tasks tables."""

    def __init__(self) -> None:
        self.projects: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.list_calls: list[dict[str, Any]] = []
        self.versions: dict[str, list[dict[str, Any]]] = {}
        self.supplements: list[dict[str, Any]] = []
        self.transactions = 0

    def add_project(self, project_id: str, name: str, work_dir: str = "", background: str = "") -> None:
        self.projects[project_id] = {
            "id": project_id, "name": name, "description": "", "work_dir": work_dir, "background": background,
            "created_at": NOW, "updated_at": NOW,
        }

    def add_task(self, task_id: str, project_id: str, status: str = "init") -> None:
        self.tasks[task_id] = {
            "id": task_id, "requirement": "r", "goal_id": "", "status": status, "phase": "pending",
            "planner_id": None, "correlation_id": "", "work_dir": "/w", "project_id": project_id,
            "created_at": NOW, "completed_at": None,
        }

    def _with_counts(self, row: dict[str, Any]) -> dict[str, Any]:
        tasks = [t for t in self.tasks.values() if t["project_id"] == row["id"]]
        return {**row, "task_count": len(tasks), "active_count": sum(t["status"] in ACTIVE for t in tasks)}

    def _name_taken(self, name: str, other_than: str = "") -> bool:
        return any(p["name"].lower() == name.lower() and p["id"] != other_than for p in self.projects.values())

    async def list_projects(self, **_: Any) -> list[dict[str, Any]]:
        rows = sorted(self.projects.values(), key=lambda p: p["name"].lower())
        return [self._with_counts(p) for p in rows]

    async def get_project(self, project_id: str, **_: Any) -> dict[str, Any] | None:
        row = self.projects.get(project_id)
        return self._with_counts(row) if row else None

    async def find_project_by_name(self, name: str, **_: Any) -> dict[str, Any] | None:
        return next((self._with_counts(p) for p in self.projects.values() if p["name"].lower() == name.lower()), None)

    async def create_project(self, *, name: str, description: str = "", work_dir: str = "", background: str = "",
                             execution: dict[str, Any] | None = None, pool: Any = None) -> dict[str, Any]:
        if self._name_taken(name):
            raise asyncpg.UniqueViolationError("duplicate key value violates unique constraint")
        project_id = f"proj-{len(self.projects):012d}"
        self.add_project(project_id, name, work_dir, background)
        self.projects[project_id].update(description=description, **(execution or {}))
        return dict(self.projects[project_id])

    async def update_project(self, project_id: str, *, name: str | None = None, description: str | None = None,
                             work_dir: str | None = None, background: str | None = None,
                             execution: dict[str, Any] | None = None, pool: Any = None) -> bool:
        row = self.projects.get(project_id)
        if row is None:
            return False
        row.update(execution or {})
        if name is not None and self._name_taken(name, other_than=project_id):
            raise asyncpg.UniqueViolationError("duplicate key value violates unique constraint")
        for key, value in (("name", name), ("description", description), ("work_dir", work_dir),
                           ("background", background)):
            if value is not None:
                row[key] = value
        return True

    async def delete_project(self, project_id: str, **_: Any) -> bool:
        if any(t["project_id"] == project_id for t in self.tasks.values()):
            raise asyncpg.ForeignKeyViolationError("still referenced from table tasks")
        return self.projects.pop(project_id, None) is not None

    async def create_task(self, *, task_id: str, project_id: str, work_dir: str = "", status: str = "pending",
                          pool: Any = None, **fields: Any) -> dict[str, Any]:
        self.add_task(task_id, project_id, status)
        self.tasks[task_id].update(work_dir=work_dir, pool=pool, **fields)
        return {"task_id": task_id, "created_at": NOW.isoformat()}

    async def project_tasks(self, project_id: str, **_: Any) -> list[dict[str, Any]]:
        return [{"id": task["id"], "status": task["status"]}
                for task in self.tasks.values() if task["project_id"] == project_id]

    async def delete_task(self, task_id: str, **_: Any) -> bool:
        return self.tasks.pop(task_id, None) is not None

    async def set_task_project(self, task_id: str, project_id: str, **_: Any) -> bool:
        if task_id not in self.tasks:
            return False
        self.tasks[task_id]["project_id"] = project_id
        return True

    async def list_tasks(self, *, limit: int = 50, offset: int = 0, project_id: str | None = None, **_: Any) -> list[dict[str, Any]]:
        self.list_calls.append({"limit": limit, "project_id": project_id})
        rows = [t for t in self.tasks.values() if project_id is None or t["project_id"] == project_id]
        return [{**t, "project_name": self.projects[t["project_id"]]["name"]} for t in rows]

    async def count_by_status(self, *, project_id: str | None = None, **_: Any) -> dict[str, int]:
        counts: dict[str, int] = {}
        for t in self.tasks.values():
            if project_id is None or t["project_id"] == project_id:
                counts[t.get("status", "pending")] = counts.get(t.get("status", "pending"), 0) + 1
        return counts

    async def task_exists(self, task_id: str, **_: Any) -> bool:
        return task_id in self.tasks

    async def get_task(self, task_id: str, **_: Any) -> dict[str, Any] | None:
        row = self.tasks.get(task_id)
        return dict(row) if row else None

    async def get_task_with_steps(self, task_id: str, **_: Any) -> dict[str, Any] | None:
        row = self.tasks.get(task_id)
        if row is None:
            return None
        return {**row, "project_name": self.projects[row["project_id"]]["name"], "steps": []}

    async def task_costs(self, task_ids: list[str], **_: Any) -> dict[str, dict[str, Any]]:
        """No runs recorded yet: every task has cost nothing."""
        return {task_id: {"cost_usd": 0.0, "runs": 0} for task_id in task_ids}

    async def requirement_versions(self, task_id: str, **_: Any) -> list[dict[str, Any]]:
        return list(self.versions.get(task_id, []))

    async def edit_requirement(self, task_id: str, text: str, *, via: str, delivered: bool, **_: Any) -> int | None:
        """``task_changes.edit_requirement``: version 1 is the text the task had, then each edit."""
        task = self.tasks.get(task_id)
        if task is None:
            return None
        versions = self.versions.setdefault(task_id, [])
        if not versions:
            versions.append({"version": 1, "text": task["requirement"], "via": "created", "delivered": True})
        versions.append({"version": len(versions) + 1, "text": text, "via": via, "delivered": delivered})
        task["requirement"] = text
        return len(versions)

    async def set_task_title(self, task_id: str, title: Any, **_: Any) -> bool:
        """``tasks.set_task_title``: the normalised title; an unknown task is False."""
        stored = db_tasks.task_title(title)
        if stored is None:
            raise ValueError("a task's title cannot be empty")
        if task_id not in self.tasks:
            return False
        self.tasks[task_id]["title"] = stored
        return True

    async def add_supplement(self, task_id: str, text: str, *, via: str, delivered: bool = False, **_: Any) -> int:
        self.supplements.append({"task_id": task_id, "text": text, "via": via, "delivered": delivered})
        return len(self.supplements)

    async def profile_overrides(self, task_id: str, **_: Any) -> dict[str, Any]:
        """No task here chose an Agent Profile of its own."""
        return {}

    async def manager_actions(self, task_id: str, **_: Any) -> list[dict[str, Any]]:
        """The Manager has done nothing to these tasks."""
        return []

    async def list_layers(self, project_id: str | None = None, **_: Any) -> list[dict[str, Any]]:
        """No agent settings layer is set: every limit is the built-in one."""
        return []

    async def fetchrow(self, query: str, project_id: str) -> dict[str, Any] | None:
        """Directory updates re-read the project under a row lock before writing."""
        assert query == "SELECT * FROM projects WHERE id = $1 FOR UPDATE"
        return self.projects.get(project_id)

    async def fetchval(self, query: str) -> bool:
        """No prompt text has stored marks."""
        assert query == "SELECT EXISTS (SELECT 1 FROM prompt_untrusted_inputs)"
        return False

    @asynccontextmanager
    async def transaction(self) -> Any:
        self.transactions += 1
        yield self


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    fake = _Store()
    for name in ("list_projects", "get_project", "find_project_by_name", "create_project", "update_project", "delete_project"):
        monkeypatch.setattr(db_projects, name, getattr(fake, name))
    for name in ("create_task", "set_task_project", "list_tasks", "count_by_status", "task_exists", "get_task",
                 "get_task_with_steps", "project_tasks", "delete_task"):
        monkeypatch.setattr(db_tasks, name, getattr(fake, name))
    monkeypatch.setattr(db_connection, "transaction", fake.transaction)
    monkeypatch.setattr(db_llm_records, "task_costs", fake.task_costs)
    from looper.db import agent_setting_layers

    monkeypatch.setattr(agent_setting_layers, "profile_overrides", fake.profile_overrides)
    monkeypatch.setattr(agent_setting_layers, "list_layers", fake.list_layers)
    from looper.db import task_changes

    monkeypatch.setattr(task_changes, "requirement_versions", fake.requirement_versions)
    monkeypatch.setattr(task_changes, "edit_requirement", fake.edit_requirement)
    monkeypatch.setattr(task_changes, "add_supplement", fake.add_supplement)
    monkeypatch.setattr(db_tasks, "set_task_title", fake.set_task_title)
    from looper.db import manager_actions

    monkeypatch.setattr(manager_actions, "for_task", fake.manager_actions)
    monkeypatch.setattr(manager_actions, "record", AsyncMock())
    from looper.db import task_roles

    monkeypatch.setattr(task_roles, "versions", AsyncMock(return_value=[]))
    from looper.db import user_gates

    monkeypatch.setattr(user_gates, "list_for_task", AsyncMock(return_value=[]))
    # Task detail also lists waits (wait_service.waits_view). This store has none.
    from looper.db import waits as db_waits

    monkeypatch.setattr(db_waits, "list_for_task", AsyncMock(return_value=[]))
    from looper.db import advisor_advice

    monkeypatch.setattr(advisor_advice, "consults_view", AsyncMock(return_value=[]))
    from looper.db import step_workspaces, task_worktrees

    monkeypatch.setattr(step_workspaces, "list_for_task", AsyncMock(return_value=[]))
    monkeypatch.setattr(task_worktrees, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(db_tasks, "active_workspaces", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_llm_records, "role_runs", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_llm_records, "list_task_runs", AsyncMock(return_value=[]))
    # Task reads name each task's Manager; a project delete checks no task template uses it. Only the default one.
    from looper.db import managers as db_managers

    default = {"id": "manager", "name": "Manager", "deleted_at": None}
    monkeypatch.setattr(db_managers, "list_managers", AsyncMock(return_value=[default]))
    monkeypatch.setattr(db_managers, "get_manager", AsyncMock(return_value=default))
    monkeypatch.setattr(db_managers, "template_using_project", AsyncMock(return_value=None))
    monkeypatch.setattr(db_managers, "managers_scoped_to", AsyncMock(return_value=[]))
    from looper.agents import step_workspaces, task_workspaces
    from looper.db import schedules as db_schedules

    monkeypatch.setattr(db_schedules, "list_schedules", AsyncMock(return_value=[]))
    monkeypatch.setattr(step_workspaces, "remove_task", AsyncMock(return_value=0))
    monkeypatch.setattr(task_workspaces, "finish", AsyncMock(return_value=None))
    return fake


class _Writer:
    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        pass


def _server(router: TaskRouter | None = None) -> AgentHTTPServer:
    if router is None:
        router = TaskRouter(runtime_root=Path(tempfile.mkdtemp()))
    return AgentHTTPServer(web_adapter=SimpleNamespace(_address=channel_address("web")), task_router=router,
                           supervisor=SimpleNamespace(bus=SimpleNamespace(publish=AsyncMock())))


def _call(method: str, path: str, body: Any = None, *, query: dict[str, str] | None = None,
          server: AgentHTTPServer | None = None) -> tuple[int, Any]:
    """Route one API request; return the status code and the decoded JSON body."""
    if path == "/api/v1/tasks/create":
        from tests.test_api_v1_ops_db import _v1

        status, answer = asyncio.run(_v1(method, path, body, ops=ClientOps(SimpleNamespace())))
        return status, answer["result"] if answer["status"] == "ok" else {"error": answer["error"]["message"]}
    raw = body if isinstance(body, bytes) else (b"" if body is None else json.dumps(body).encode())
    writer = _Writer()
    server = server or _server()
    if path.startswith("/api/v1/"):
        from looper.agents.ops.service import Platform

        server._client_ops = ClientOps(Platform(bus=getattr(server._supervisor, "bus", None),
                                                task_router=server._task_router))
        asyncio.run(server._handle_v1(method, path, query or {}, {}, raw, writer, api_v1.OPERATOR))
    else:
        asyncio.run(server._route_api(method, path, query or {}, raw, writer))
    head, _, payload = writer.data.partition(b"\r\n\r\n")
    answer = json.loads(payload)
    if path.startswith("/api/v1/"):
        answer = answer["result"] if answer["status"] == "ok" else {"error": answer["error"]["message"]}
        if path.startswith("/api/v1/project_admin/"):
            answer = answer.get("project", answer)
    return int(head.split()[1]), answer


class TestProjectEndpoints:
    def test_create_returns_the_project(self, store: _Store) -> None:
        status, body = _call("POST", "/api/v1/project_admin/create", {"name": "  tetris ", "description": "game", "work_dir": "~/tetris"})
        assert status == 200
        assert body["project_id"].startswith("proj-")
        assert (body["name"], body["description"]) == ("tetris", "game")
        assert body["work_dir"] == os.path.join(os.path.expanduser("~"), "tetris")
        assert (body["task_count"], body["active_count"]) == (0, 0)
        assert set(body) == {"project_id", "name", "description", "work_dir", "background", "created_at",
                             "updated_at", "task_count", "active_count", "schedule_count", "task_budget_usd", "task_budget_action",
                             "supervise_interval_seconds", "review_policy", "distill_lessons", "step_workspaces",
                             "workspace_links", "verification_paths", "max_step_retries", "planner_roles", "wait_commands", "role_text_max_chars",
                             "user_gates", "gate_reminder_hours", "agent_room", "room_post_per_minute",
                             "room_broadcasts_per_run", "room_message_max_chars", "room_messages_per_task",
                             "room_ping_pong_rounds", "room_wait_max_seconds", "room_consult_budget_usd",
                             "room_consult_timeout_seconds", "room_consults_per_task", "task_workspaces",
                             "operator_notes", "vault", "dependency_conditions", "default_workflow", "advisor",
                             "advisor_consult_budget_usd", "advisor_budget_usd", "advisor_consults_per_task",
                             "advisor_consults_per_step", "advisor_fallback_profile", "advisor_internal_domains"}
        assert body["dependency_conditions"] is None

    def test_work_dir_is_optional(self, store: _Store) -> None:
        status, body = _call("POST", "/api/v1/project_admin/create", {"name": "notes"})
        assert status == 200 and (body["work_dir"], body["background"]) == ("", "")

    @pytest.mark.parametrize("body", [
        b"{not json", [], {}, {"name": ""}, {"name": "   "}, {"name": 7}, {"name": "x" * 81},
        {"name": "a", "work_dir": "relative/dir"}, {"name": "a", "description": 3},
        {"name": "a", "background": 5}, {"name": "a", "worker_harness_prompt": "x"},
    ])
    def test_create_rejects_a_bad_request(self, store: _Store, body: Any) -> None:
        status, response = _call("POST", "/api/v1/project_admin/create", body)
        assert status == 400 and response["error"]
        assert store.projects == {}

    def test_create_accepts_an_80_character_name(self, store: _Store) -> None:
        assert _call("POST", "/api/v1/project_admin/create", {"name": "x" * 80})[0] == 200

    def test_create_rejects_a_taken_name_whatever_its_case(self, store: _Store) -> None:
        store.add_project("proj-a", "Tetris")
        status, body = _call("POST", "/api/v1/project_admin/create", {"name": "TETRIS"})
        assert status == 409 and "TETRIS" in body["error"]

    def test_list_reports_a_database_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def broken(**_: Any) -> list[dict[str, Any]]:
            raise ConnectionError("database is down")

        monkeypatch.setattr(db_projects, "list_projects", broken)
        assert _call("POST", "/api/v1/project_admin/list", {}) == (503, {"error": "the operation failed; try again later"})

    def test_update_changes_only_the_given_fields(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris", "/srv/tetris")
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"description": "falling blocks"}})
        assert status == 200
        assert (body["name"], body["description"], body["work_dir"]) == ("tetris", "falling blocks", "/srv/tetris")

    def test_update_with_an_empty_work_dir_clears_the_default(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris", "/srv/tetris")
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"name": "Tetris", "work_dir": ""}})
        assert status == 200 and (body["name"], body["work_dir"]) == ("Tetris", "")
        assert store.transactions == 1

    @pytest.mark.parametrize("body", [[], {}, {"name": ""}, {"work_dir": "rel"}, {"description": None}])
    def test_update_rejects_a_bad_request(self, store: _Store, body: Any) -> None:
        store.add_project("proj-a", "tetris")
        assert _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": body})[0] == 400

    def test_update_of_an_unknown_project_is_404(self, store: _Store) -> None:
        assert _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-nope', "fields": {"name": "x"}})[0] == 404

    def test_update_to_a_taken_name_is_409(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris")
        store.add_project("proj-b", "notes")
        assert _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-b', "fields": {"name": "Tetris"}})[0] == 409

    def test_delete_an_empty_project(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris")
        assert _call("POST", "/api/v1/project_admin/delete", {"project_id": 'proj-a'}) == (200, {"deleted": "proj-a"})
        assert store.projects == {}

    def test_delete_of_a_project_also_deletes_its_tasks(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris")
        store.add_task("task-1", "proj-a", "completed")
        status, body = _call("POST", "/api/v1/project_admin/delete", {"project_id": 'proj-a'})
        assert (status, body) == (200, {"deleted": "proj-a"})
        assert store.projects == {} and store.tasks == {}

    def test_delete_of_an_unknown_project_is_404(self, store: _Store) -> None:
        assert _call("POST", "/api/v1/project_admin/delete", {"project_id": 'proj-nope'})[0] == 404


class TestProjectBackground:
    """A project's background goes into its task agents' system prompt; up to 10000 characters."""

    @pytest.mark.parametrize(("raw", "stored"), [
        ("", ""),
        ("\n \n\t\n", ""),
        ("x", "x"),
        ("\r\n\r\n  x\r\n\r\ny\r\n", "  x\r\n\r\ny"),
        # The first line keeps its indentation and inner blank lines stay.
        ("\n \n  - use uv\n\n  - Python 3.12\n\n\t\n", "  - use uv\n\n  - Python 3.12"),
    ])
    def test_only_the_blank_lines_around_it_are_trimmed(self, raw: str, stored: str) -> None:
        from looper.agents.projects import project_background

        assert project_background(raw) == stored

    def test_the_limit_is_10000_characters(self, store: _Store) -> None:
        assert _call("POST", "/api/v1/project_admin/create", {"name": "a", "background": "x" * 10000})[0] == 200
        status, body = _call("POST", "/api/v1/project_admin/create", {"name": "b", "background": "x" * 10001})
        assert status == 400 and "10000" in body["error"]
        assert [p["name"] for p in store.projects.values()] == ["a"]
        # Blank lines around it do not count.
        assert _call("POST", "/api/v1/project_admin/create", {"name": "c", "background": "\n\n" + "x" * 10000 + "\n\n"})[0] == 200

    def test_put_sets_it_and_an_empty_string_clears_it(self, store: _Store) -> None:
        store.add_project("proj-a", "calc", "/srv/calc", background="old")
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"background": "Use uv.\n"}})
        assert status == 200 and body["background"] == "Use uv."
        assert (body["name"], body["work_dir"]) == ("calc", "/srv/calc")  # the rest is kept
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"background": ""}})
        assert status == 200 and body["background"] == ""

    def test_a_new_project_made_with_a_task_takes_it(self, store: _Store) -> None:
        status, body = _call("POST", "/api/v1/tasks/create", {
            "requirement": "r", "work_dir": "/tmp/calc",
            "project": {"name": "calc", "background": " Use uv.\n"},
        })
        assert status == 200
        assert store.projects[body["project_id"]]["background"] == " Use uv."


class TestMovedProjectFields:
    """A project's harness overrides, model and per-run cap are agent settings now (its layers)."""

    @pytest.mark.parametrize("field", ["planner_harness_prompt", "worker_harness_prompt", "model", "run_budget_usd"])
    def test_create_update_and_a_new_project_with_a_task_refuse_them(self, store: _Store, field: str) -> None:
        status, body = _call("POST", "/api/v1/project_admin/create", {"name": "calc", field: "x"})
        assert status == 400 and "declared schema" in body["error"] and store.projects == {}
        store.add_project("proj-c", "c")
        assert _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-c', "fields": {"name": "renamed", field: "x"}})[0] == 400
        assert store.projects["proj-c"]["name"] == "c"
        status, _ = _call("POST", "/api/v1/tasks/create", {"requirement": "r", "work_dir": "/tmp/calc",
                                                        "project": {"name": "calc", field: "x"}})
        assert status == 400 and list(store.projects) == ["proj-c"]


class TestTaskCreate:
    def test_in_an_existing_project_uses_its_directory(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris", "/srv/tetris")
        status, body = _call("POST", "/api/v1/tasks/create", {"requirement": " build it ", "project_id": "proj-a"})
        assert status == 200
        assert body["project_id"] == "proj-a" and body["status"] == "init"
        task = store.tasks[body["task_id"]]
        assert (task["project_id"], task["work_dir"], task["requirement"], task["status"]) == (
            "proj-a", "/srv/tetris", "build it", "init")
        assert store.transactions == 0

    def test_an_explicit_directory_wins_over_the_projects(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris", "/srv/tetris")
        status, body = _call("POST", "/api/v1/tasks/create",
                             {"requirement": "r", "project_id": "proj-a", "work_dir": "/tmp/other/"})
        assert status == 200 and store.tasks[body["task_id"]]["work_dir"] == "/tmp/other"

    def test_with_a_new_project_creates_both_in_one_transaction(self, store: _Store) -> None:
        status, body = _call("POST", "/api/v1/tasks/create", {
            "requirement": "r", "project": {"name": " notes ", "description": "d", "work_dir": "~/notes"},
            "config": {"k": 1}, "goal_id": "g",
        })
        assert status == 200
        (project,) = store.projects.values()
        notes_dir = os.path.join(os.path.expanduser("~"), "notes")
        assert (project["name"], project["description"], project["work_dir"]) == ("notes", "d", notes_dir)
        task = store.tasks[body["task_id"]]
        assert body["project_id"] == project["id"] == task["project_id"]
        assert (task["work_dir"], task["config"], task["goal_id"], task["pool"]) == (notes_dir, {"k": 1}, "g", store)
        assert store.transactions == 1

    def test_a_new_project_keeps_only_its_own_directory(self, store: _Store) -> None:
        status, body = _call("POST", "/api/v1/tasks/create",
                             {"requirement": "r", "project": {"name": "notes"}, "work_dir": "/tmp/notes"})
        assert status == 200
        assert store.projects[body["project_id"]]["work_dir"] == ""
        assert store.tasks[body["task_id"]]["work_dir"] == "/tmp/notes"

    @pytest.mark.parametrize("fields", [
        {},
        {"project_id": None, "project": None},
        {"project_id": "", "project": None},
        {"project_id": "proj-a", "project": {"name": "notes"}},
    ])
    def test_needs_exactly_one_project_field(self, store: _Store, fields: dict[str, Any]) -> None:
        store.add_project("proj-a", "tetris", "/srv/tetris")
        status, body = _call("POST", "/api/v1/tasks/create", {"requirement": "r", "work_dir": "/tmp", **fields})
        assert status == 400 and body["error"] == "the request does not match the declared schema"
        assert store.tasks == {}

    @pytest.mark.parametrize("fields", [
        {"project": "notes"},
        {"project": {"name": ""}},
        {"project": {"name": "notes", "work_dir": "rel"}},
        {"project_id": "proj-a", "work_dir": "relative/dir"},
        {"project_id": "proj-a", "work_dir": 5},
        {"project_id": 5},
        {"project_id": "proj-a", "config": "{}"},
    ])
    def test_rejects_bad_project_directory_or_config_fields(self, store: _Store, fields: dict[str, Any]) -> None:
        store.add_project("proj-a", "tetris", "/srv/tetris")
        assert _call("POST", "/api/v1/tasks/create", {"requirement": "r", **fields})[0] == 400
        assert store.tasks == {} and len(store.projects) == 1

    @pytest.mark.parametrize("project", [{"project_id": "proj-a"}, {"project": {"name": "notes"}}])
    def test_without_any_directory_is_refused(self, store: _Store, project: dict[str, Any]) -> None:
        store.add_project("proj-a", "tetris")  # no default directory
        status, body = _call("POST", "/api/v1/tasks/create", {"requirement": "r", "work_dir": " ", **project})
        assert status == 400
        assert body["error"] == "a work directory is required: set one on the task or on its project"
        assert store.tasks == {} and list(store.projects) == ["proj-a"]

    def test_requires_a_requirement(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris", "/srv/tetris")
        assert _call("POST", "/api/v1/tasks/create", {"requirement": " ", "project_id": "proj-a"})[0] == 400

    def test_unknown_project_id_is_404(self, store: _Store) -> None:
        status, _ = _call("POST", "/api/v1/tasks/create", {"requirement": "r", "project_id": "proj-nope", "work_dir": "/tmp"})
        assert status == 404 and store.tasks == {}

    def test_a_new_project_with_a_taken_name_is_409(self, store: _Store) -> None:
        store.add_project("proj-a", "Notes", "/srv/notes")
        status, _ = _call("POST", "/api/v1/tasks/create", {"requirement": "r", "project": {"name": "notes"}, "work_dir": "/tmp"})
        assert status == 409
        assert store.tasks == {} and list(store.projects) == ["proj-a"]


class TestTaskProject:
    def test_a_running_task_moves_and_its_live_entry_follows(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris")
        store.add_project("proj-b", "notes")
        store.add_task("task-1", "proj-a", "running")
        router = TaskRouter(runtime_root=Path(tempfile.mkdtemp()))
        live = Task(task_id="task-1", requirement="r", goal_id="", work_dir="/w", project_id="proj-a", status="running")
        router._tasks = {"task-1": live}

        status, body = _call("POST", "/api/v1/tasks/move", {"task_id": "task-1", "project_id": "proj-b"}, server=_server(router))

        assert (status, body) == (200, {"task_id": "task-1", "project_id": "proj-b", "project_name": "notes"})
        assert store.tasks["task-1"]["project_id"] == "proj-b"
        assert live.project_id == "proj-b" and live.status == "running"

    def test_a_task_the_router_does_not_hold_moves_too(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris")
        store.add_project("proj-b", "notes")
        store.add_task("task-1", "proj-a", "completed")
        assert _call("POST", "/api/v1/tasks/move", {"task_id": "task-1", "project_id": "proj-b"})[0] == 200
        assert store.tasks["task-1"]["project_id"] == "proj-b"

    @pytest.mark.parametrize(("task_id", "body", "status"), [
        ("task-1", {"project_id": "proj-nope"}, 404),
        ("task-nope", {"project_id": "proj-b"}, 404),
        ("task-1", {}, 400),
        ("task-1", {"project_id": ""}, 400),
        ("task-1", b"{", 400),
    ])
    def test_rejects(self, store: _Store, task_id: str, body: Any, status: int) -> None:
        store.add_project("proj-a", "tetris")
        store.add_project("proj-b", "notes")
        store.add_task("task-1", "proj-a")
        assert _call("POST", "/api/v1/tasks/move", (body if isinstance(body, bytes) else {"task_id": task_id, **body}))[0] == status
        assert store.tasks["task-1"]["project_id"] == "proj-a"


class TestTaskReads:
    def test_list_passes_the_project_filter_and_shows_the_project(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris")
        store.add_project("proj-b", "notes")
        store.add_task("task-1", "proj-a")
        store.add_task("task-2", "proj-b")
        status, body = _call("POST", "/api/v1/tasks/page", {"project_id": "proj-b"})
        assert status == 200
        assert store.list_calls == [{"limit": 51, "project_id": "proj-b"}]  # one more: is there a next page?
        (task,) = body["tasks"]
        assert (task["task_id"], task["project_id"], task["project_name"], task["work_dir"]) == (
            "task-2", "proj-b", "notes", "/w")
        assert len(_call("POST", "/api/v1/tasks/page", {})[1]["tasks"]) == 2  # without a filter, every project's
        assert store.list_calls[-1] == {"limit": 51, "project_id": None}

    def test_detail_shows_the_project(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris")
        store.add_task("task-1", "proj-a")
        status, body = _call("POST", "/api/v1/tasks/detail", {"task_id": "task-1"})
        assert status == 200 and (body["project_id"], body["project_name"]) == ("proj-a", "tetris")


class TestStartReadyTask:
    """``task_control.start`` starts a ready task through the TaskRouter (``TASK_START``), and only one."""

    @staticmethod
    def _call(task_id: str) -> tuple[int, Any, list[Any]]:
        from looper.agents.message import channel_address

        published: list[Any] = []

        async def publish(envelope: Any) -> None:
            published.append(envelope)

        server = AgentHTTPServer(web_adapter=SimpleNamespace(_address=channel_address("web")),
                                 task_router=TaskRouter(runtime_root=Path(tempfile.mkdtemp())),
                                 supervisor=SimpleNamespace(bus=SimpleNamespace(publish=publish)))
        status, body = _call("POST", "/api/v1/ops/task_control/start", {"task_id": task_id}, server=server)
        return status, body, published

    def test_a_ready_task_is_started_through_the_router(self, store: _Store) -> None:
        from looper.agents.message import TASK_ROUTER_ADDRESS, MessageType

        store.add_project("proj-a", "tetris")
        store.add_task("task-1", "proj-a", "init")
        status, body, (envelope,) = self._call("task-1")
        assert (status, body) == (200, {"task_id": "task-1", "started": True})
        assert (envelope.message_type, envelope.target, envelope.payload) == (
            MessageType.TASK_START, TASK_ROUTER_ADDRESS, {"task_id": "task-1"})

    @pytest.mark.parametrize("task_status", ["pending", "running", "stopped", "failed", "cancelled", "completed"])
    def test_a_task_that_is_not_ready_is_409(self, store: _Store, task_status: str) -> None:
        store.add_project("proj-a", "tetris")
        store.add_task("task-1", "proj-a", task_status)
        status, body, published = self._call("task-1")
        assert (status, published) == (409, [])
        assert task_status in body["error"]

    def test_an_unknown_task_is_404(self, store: _Store) -> None:
        status, _, published = self._call("task-nope")
        assert (status, published) == (404, [])


class TestRenameTask:
    """``task_update`` sets a task's title in any status and notes it in the task's history."""

    @pytest.mark.parametrize("task_status", ["init", "running", "completed", "cancelled"])
    def test_any_status_can_be_renamed(self, store: _Store, task_status: str) -> None:
        store.add_project("proj-a", "tetris")
        store.add_task("task-1", "proj-a", task_status)
        status, body = _call("POST", "/api/v1/ops/task_update", {"task_id": "task-1", "title": "  Tetris \n game  "})
        assert (status, body) == (200, {"task_id": "task-1", "title": "Tetris game", "changed": ["title"]})
        assert store.tasks["task-1"]["title"] == "Tetris game"
        assert [(s["task_id"], s["via"], s["delivered"]) for s in store.supplements] == [("task-1", "client:operator", True)]
        assert "Tetris game" in store.supplements[0]["text"]

    def test_the_same_title_is_not_noted_again(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris")
        store.add_task("task-1", "proj-a", "running")
        status, body = _call("POST", "/api/v1/ops/task_update", {"task_id": "task-1", "title": "x" * db_tasks.TITLE_MAX_CHARS})
        assert (status, body["title"]) == (200, "x" * db_tasks.TITLE_MAX_CHARS)
        assert _call("POST", "/api/v1/ops/task_update", {"task_id": "task-1", "title": "x" * db_tasks.TITLE_MAX_CHARS})[0] == 200
        assert len(store.supplements) == 1

    @pytest.mark.parametrize(("body", "problem"), [
        ({}, "give at least one"),
        ({"title": 5}, "title must be a string"),
        ({"title": None}, "give at least one"),
        ({"title": " \n "}, "title must not be empty"),
    ])
    def test_a_missing_or_empty_title_is_refused(self, store: _Store, body: Any, problem: str) -> None:
        store.add_project("proj-a", "tetris")
        store.add_task("task-1", "proj-a", "running")
        status, answer = _call("POST", "/api/v1/ops/task_update", {"task_id": "task-1", **body})
        assert status == 400 and problem in answer["error"]
        assert "title" not in store.tasks["task-1"] and store.supplements == []

    def test_an_unknown_task_is_not_found(self, store: _Store) -> None:
        assert _call("POST", "/api/v1/ops/task_update", {"task_id": "task-9", "title": "x"})[0] == 404


class TestEditRequirement:
    """``tasks.requirement_update`` edits the requirement of a task that has not ended, keeping every
    version; a running task's Planner is woken to get it in a turn."""

    @staticmethod
    def _call(task_id: str, body: Any, *, planner: bool = False) -> tuple[int, Any, list[Any]]:
        from looper.agents.message import channel_address
        from looper.agents.tiers.planner import PlannerAgent

        published: list[Any] = []

        async def publish(envelope: Any) -> None:
            published.append(envelope)

        router = TaskRouter(runtime_root=Path(tempfile.mkdtemp()))
        if planner:
            router._planners = {task_id: PlannerAgent(task_id=task_id, runtime_root=Path(tempfile.mkdtemp()))}
        server = AgentHTTPServer(web_adapter=SimpleNamespace(_address=channel_address("web")), task_router=router,
                                 supervisor=SimpleNamespace(bus=SimpleNamespace(publish=publish)))
        status, answer = _call("POST", "/api/v1/tasks/requirement_update", {"task_id": task_id, **body}, server=server)
        return status, answer, published

    @pytest.mark.parametrize(("task_status", "planner", "delivered"), [
        ("init", False, True),  # not started: it plans the new text
        ("pending", False, False),  # waiting for room: its PLAN turn gets the edit
        ("running", True, False),  # its Planner gets the edit in a turn
    ])
    def test_an_edit_is_kept_as_a_version(self, store: _Store, task_status: str, planner: bool,
                                          delivered: bool) -> None:
        from looper.agents.message import MessageType, planner_address

        store.add_project("proj-a", "tetris")
        store.add_task("task-1", "proj-a", task_status)
        status, body, published = self._call("task-1", {"requirement": "r, with a CLI"}, planner=planner)
        assert (status, body) == (200, {"task_id": "task-1", "version": 2, "requirement": "r, with a CLI"})
        assert [(v["version"], v["text"], v["delivered"]) for v in store.versions["task-1"]] == [
            (1, "r", True), (2, "r, with a CLI", delivered)]
        assert [(e.message_type, e.target) for e in published] == (
            [(MessageType.TASK_CHANGE, planner_address("task-1"))] if planner else [])

    @pytest.mark.parametrize(("task_status", "body", "expected"), [
        ("completed", {"requirement": "new"}, 409),
        ("stopped", {"requirement": "new"}, 409),
        ("running", {"requirement": "  "}, 400),
        ("running", {}, 400),
        ("running", {"requirement": "r"}, 400),  # unchanged
        ("running", {"requirement": "x" * 32_001}, 400),  # too long to keep whole
    ])
    def test_rejects(self, store: _Store, task_status: str, body: Any, expected: int) -> None:
        store.add_project("proj-a", "tetris")
        store.add_task("task-1", "proj-a", task_status)
        status, _, published = self._call("task-1", body)
        assert (status, published, store.versions) == (expected, [], {})

    def test_an_unknown_task_is_404(self, store: _Store) -> None:
        assert self._call("task-nope", {"requirement": "x"})[0] == 404

    def test_a_requirement_too_long_to_keep_whole_is_refused_where_it_comes_in(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris")
        store.add_task("task-1", "proj-a", "init")
        status, body = _call("POST", "/api/v1/tasks/configure", {"task_id": "task-1", "requirement": "x" * 32_001})
        assert status == 400 and body["error"] == "the requirement has 32001 characters; at most 32000 are allowed"
        status, body = _call("POST", "/api/v1/tasks/create", {"requirement": "x" * 32_001, "project_id": "proj-a",
                                                           "work_dir": "/tmp/t"})
        assert status == 400 and body["error"] == "the request does not match the declared schema"
        assert "task-1" not in store.versions and len(store.tasks) == 1
        # The longest one is taken whole.
        assert _call("POST", "/api/v1/tasks/create", {"requirement": "x" * 32_000, "project_id": "proj-a",
                                                   "work_dir": "/tmp/t"})[0] == 200

    def test_the_task_pages_edit_of_a_task_not_started_is_kept_as_a_version_too(self, store: _Store) -> None:
        store.add_project("proj-a", "tetris")
        store.add_task("task-1", "proj-a", "init")
        status, body = _call("POST", "/api/v1/tasks/configure", {"task_id": "task-1", "requirement": "r2"})
        assert (status, body["requirement"]) == (200, "r2")
        assert [(v["version"], v["text"], v["via"]) for v in store.versions["task-1"]] == [
            (1, "r", "created"), (2, "r2", "task_page")]


def test_a_chat_message_to_a_planner_is_stored_as_a_supplement(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import projects
    from looper.agents.message import MANAGER_ADDRESS, planner_address
    from looper.db import task_changes

    stored: list[tuple[str, str, str]] = []

    async def add_supplement(task_id: str, text: str, *, via: str, **_: Any) -> int:
        stored.append((task_id, text, via))
        return 7

    monkeypatch.setattr(task_changes, "add_supplement", add_supplement)
    assert asyncio.run(projects.store_chat_supplement(planner_address("task-1"), "use CSV")) == 7
    assert asyncio.run(projects.store_chat_supplement(MANAGER_ADDRESS, "hello")) is None
    assert stored == [("task-1", "use CSV", "chat")]
