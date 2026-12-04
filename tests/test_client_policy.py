"""``client_policy``: an API client's writes are refused unless its typed allowlist names them; reads are not judged.

The structural tests enumerate every registry a client reaches (the ``/api/v1`` operations, the Manager's tools, the
client chat session's tools, the configuration import's sections): a write added later fails them until it is
classified in ``ALLOWED`` or ``REFUSED``.
"""

import asyncio
from pathlib import Path

import pytest

from looper.agents import api_v1, session_visibility
from looper.agents.ops import Risk, client_policy
from looper.agents.ops.client_policy import ALLOWED, MESSAGE, REFUSED, Reason, Refusal
from looper.agents.ops.service import MANAGER_TOOLS
from looper.agents.v1_domains.configuration import CONFIG_IMPORT_DOCUMENT


def _tool_writes(tools):
    """The operation ids of every write a tool list offers, one per action."""
    found = set()
    for tool in tools:
        required = tool.schema.get("required") or ()
        actions = tool.schema["properties"]["action"]["enum"] if "action" in required else [None]
        for action in actions:
            arguments = {"action": action} if action else {}
            if tool.risk_of(arguments) is not Risk.READ:
                found.add(client_policy.tool_operation(tool, arguments))
    return found


def _client_writes():
    operations = {op.operation_id for op in api_v1.operations()
                  if not op.operator_only and client_policy.writes(op)}
    return operations | _tool_writes(MANAGER_TOOLS)


def test_every_client_reachable_write_is_classified_once():
    writes = _client_writes()
    assert writes - set(ALLOWED) - set(REFUSED) == set(), "classify the new write in ops/client_policy.py"
    assert set(ALLOWED) & set(REFUSED) == set()
    assert (set(ALLOWED) | set(REFUSED)) - writes == set(), "a stale entry: the write is gone"


def test_the_client_chat_sessions_write_tools_are_allowlisted():
    tools = [tool for tool in MANAGER_TOOLS if tool.name in session_visibility.CLIENT_TOOLS]
    assert {tool.name for tool in tools} == set(session_visibility.CLIENT_TOOLS)
    writes = _tool_writes(tools)
    assert writes and writes <= set(ALLOWED), writes - set(ALLOWED)


def test_the_allowlist_is_typed_and_its_file_asks_for_review():
    assert all(isinstance(grant.reason, Reason) for grant in ALLOWED.values())
    assert all(isinstance(refusal, Refusal) for refusal in REFUSED.values())
    with pytest.raises(TypeError):
        ALLOWED["anything"] = ALLOWED["task_instruct"]  # type: ignore[index]
    header = Path(client_policy.__file__).read_text().split('"""')[1]
    assert "CHANGES TO THIS FILE NEED REVIEW" in header
    own_task = {name for name, grant in ALLOWED.items() if grant.own_task}
    assert own_task == {"task_instruct", "gates.reply", "gates.end",
                        *(f"task_control.{a}" for a in ("start", "stop", "restart", "start_over", "cancel"))}


def test_provider_gateway_model_routing_and_schedule_commands_are_never_for_clients():
    never = {name for name, refusal in REFUSED.items() if refusal is Refusal.NEVER}
    assert {"providers.register", "providers.update", "settings.gateway", "models.create", "models.update",
            "model_uses.set", "schedules.create", "schedules.update", "schedule_admin.create",
            "schedule_admin.update"} <= never
    assert {"concurrency", "workspaces.discard", "schedule_admin.reset_cursor"} <= set(REFUSED)


def test_every_import_section_is_classified_and_refused_for_a_client():
    sections = set(CONFIG_IMPORT_DOCUMENT["properties"])
    assert sections == set(client_policy.IMPORT_SECTIONS) | client_policy.IMPORT_METADATA
    for section in client_policy.IMPORT_SECTIONS:
        assert client_policy.import_refusal({"format": "looper-config/v4", section: []}) == MESSAGE, section
    assert client_policy.import_refusal({"format": "looper-config/v4", "exported_at": "x"}) is None


@pytest.mark.parametrize(("operation_id", "write"), [
    ("config.import_upload", True), ("config.import_preview", True), ("config.import_apply", True),
    ("chat.send", True), ("confirm", True), ("system.check", False), ("config.export", False),
    ("chat.messages", False), ("whoami", False), ("tasks.list", False), ("tasks.create", True),
    ("task_control.cancel", True), ("gates.list", False), ("gates.reply", True)])
def test_an_operations_class_comes_from_its_typed_declaration(operation_id, write):
    operation = next(op for op in api_v1.operations() if op.operation_id == operation_id)
    assert client_policy.writes(operation) is write


def _refusal(operation_id, arguments, *, write=True, client_id="client-a"):
    return asyncio.run(client_policy.refusal(operation_id, arguments, client_id=client_id, write=write))


@pytest.mark.parametrize("operation_id", sorted(REFUSED))
def test_every_refused_write_is_refused_whatever_it_carries(operation_id):
    assert _refusal(operation_id, {}) == MESSAGE
    assert _refusal(operation_id, {"task_id": "task-own"}) == MESSAGE


def test_an_unclassified_write_is_refused_and_a_read_is_not_judged():
    assert _refusal("synthetic.future_write", {}) == MESSAGE
    assert _refusal("synthetic.future_read", {}, write=False) is None
    assert _refusal("project_admin.update", {"fields": {"background": "b"}}, write=False) is None


@pytest.fixture
def stored(monkeypatch):
    """Tasks by id with their creating client, and the projects that exist."""
    from looper.db import projects as db_projects, tasks as db_tasks

    owners = {"task-own": "client-a", "task-other": "client-b", "task-operator": None, "task-scheduled": None}

    async def get_task(task_id, **_):
        return {"id": task_id, "client_id": owners[task_id]} if task_id in owners else None

    async def find_project_by_name(name, **_):
        return {"id": "p1", "name": name} if name == "Example" else None

    monkeypatch.setattr(db_tasks, "get_task", get_task)
    monkeypatch.setattr(db_projects, "find_project_by_name", find_project_by_name)


OWN_TASK_ROWS = [("task_instruct", {"text": "t"}), ("gates.reply", {"gate": "g1", "text": "yes"}),
                 ("gates.end", {"gate": "g1"}),
                 *((f"task_control.{a}", {}) for a in ("start", "stop", "restart", "start_over", "cancel"))]


@pytest.mark.parametrize(("operation_id", "extra"), OWN_TASK_ROWS, ids=[row[0] for row in OWN_TASK_ROWS])
def test_an_own_task_write_runs_only_on_a_task_this_client_created(stored, operation_id, extra):
    assert _refusal(operation_id, {"task_id": "task-own", **extra}) is None
    for task_id in ("task-other", "task-operator", "task-scheduled", "no-such-task", None):
        assert _refusal(operation_id, {"task_id": task_id, **extra}) == MESSAGE, task_id
    assert _refusal(operation_id, {"task_id": "task-own", **extra}, client_id=None) == MESSAGE
    assert _refusal(operation_id, {"task_id": "task-own", "requirement": "r", **extra}) == MESSAGE


@pytest.mark.parametrize(("operation_id", "arguments", "refused"), [
    ("task_create", {"requirement": "r", "title": "t", "project": "Example", "work_dir": "/w", "start": True}, False),
    ("task_create", {"requirement": "r", "title": "t", "template": "k", "inputs": {"a": "b"}}, False),
    ("task_create", {"requirement": "r", "title": "t", "project": "Another"}, True),
    ("task_create", {"requirement": "r", "title": "t", "project": "Example", "profiles": {"worker": "x"}}, True),
    ("tasks.create", {"requirement": "r", "project_id": "p1", "workflow": "w", "base": "main"}, False),
    ("tasks.create", {"requirement": "r", "project": {"name": "n", "background": "b"}}, True),
    ("tasks.create", {"requirement": "r", "project_id": "p1", "profile_overrides": {}}, True),
    ("tasks.create", {"requirement": "r", "project_id": "p1", "config": {}}, True),
    ("runtimes.probe", {"runtime_id": "rt"}, False),
    ("schedule_admin.reset_planner_session", {"schedule_id": "s"}, False),
    ("schedule_admin.reset_planner_session", {"schedule_id": "s", "requirement": "r"}, True),
])
def test_an_allowlisted_write_carries_only_its_own_arguments(stored, operation_id, arguments, refused):
    assert _refusal(operation_id, arguments) == (MESSAGE if refused else None)
