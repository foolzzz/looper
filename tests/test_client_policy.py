"""``client_policy``: one typed table of four classes decides an API client's writes; reads are not judged, except
the ``NEVER`` ones.

The structural tests enumerate every registry a client reaches (the ``/api/v1`` operations, the Manager's tools, the
client chat session's tools, the configuration import's sections): a write added later fails them until it is in
``POLICY``.
"""

import asyncio
from pathlib import Path

import pytest

from looper.agents import api_v1, session_visibility
from looper.agents.ops import Risk, client_policy
from looper.agents.ops.client_policy import MESSAGE, POLICY, Class, Never, Target, never_message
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


NEVER_READS = {"config_export"}  # a read a client may not make either
# Operator-only operations never reach the table over /api/v1 (refused before it); their entries stay as the second
# line, and the Manager tool "config_export" is judged by it.
OPERATOR_ONLY_ENTRIES = {"config.export", "config.import_preview", "config.import_upload", "config.import_apply",
                         "config.import_cancel", "system.check",
                         "model_modes.create", "model_modes.update", "model_modes.delete",
                         "model_modes.copy", "model_modes.switch", "model_modes.save_current"}


def _of(kind):
    return {name for name, rule in POLICY.items() if rule.kind is kind}


def test_the_table_is_total_over_every_client_reachable_write():
    writes = _client_writes()
    assert writes - set(POLICY) == set(), "classify the new write in ops/client_policy.py"
    operator_only = {op.operation_id for op in api_v1.operations() if op.operator_only}
    assert OPERATOR_ONLY_ENTRIES <= operator_only and OPERATOR_ONLY_ENTRIES <= _of(Class.NEVER)
    assert set(POLICY) - writes == NEVER_READS | OPERATOR_ONLY_ENTRIES, "a stale entry: the write is gone"
    reads = {op.operation_id for op in api_v1.operations() if not op.operator_only} | {
        tool.name.removeprefix("looper_") for tool in MANAGER_TOOLS}
    assert NEVER_READS <= reads and NEVER_READS <= _of(Class.NEVER)


def test_the_client_chat_sessions_write_tools_are_allowed():
    tools = [tool for tool in MANAGER_TOOLS if tool.name in session_visibility.CLIENT_TOOLS]
    assert {tool.name for tool in tools} == set(session_visibility.CLIENT_TOOLS)
    writes = _tool_writes(tools)
    assert writes and writes <= _of(Class.ALLOW_OWN) | _of(Class.ALLOW), writes


def test_the_table_is_typed_and_its_file_asks_for_review():
    assert {type(rule.kind) for rule in POLICY.values()} == {Class}
    with pytest.raises(TypeError):
        POLICY["anything"] = POLICY["task_instruct"]  # type: ignore[index]
    with pytest.raises(TypeError):
        POLICY["profiles.update"].never["fields.custom_prompt"] = Never.COMMAND  # type: ignore[index]
    header = Path(client_policy.__file__).read_text().split('"""')[1]
    assert "CHANGES TO THIS FILE NEED REVIEW" in header
    for name, rule in POLICY.items():
        assert (rule.what is not None) is (rule.kind is Class.NEVER), name
        assert (rule.target is not None) is (rule.kind is Class.ALLOW_OWN), name
        assert rule.fields is None or rule.kind in (Class.ALLOW_OWN, Class.ALLOW), name
        assert not rule.never or rule.kind in (Class.AWAIT_REQUEST, Class.ALLOW_OWN), name
    assert _of(Class.ALLOW_OWN) == {"task_create", "tasks.create", "task_instruct", "gates.reply", "gates.end",
                                    *(f"task_control.{a}" for a in ("start", "stop", "restart", "start_over",
                                                                    "cancel"))}
    assert _of(Class.ALLOW) == {"chat.send", "confirm", "runtimes.probe", "schedule_admin.reset_planner_session"}
    assert client_policy.requestable("tasks.requirement_update") and client_policy.requestable("profiles.update")
    assert not any(client_policy.requestable(name) for name in _of(Class.NEVER) | _of(Class.ALLOW))


def test_what_is_never_for_clients():
    never = {name: POLICY[name].what for name in _of(Class.NEVER)}
    assert never == {
        "config.export": Never.CONFIGURATION_EXPORT, "config_export": Never.CONFIGURATION_EXPORT,
        "config.import_preview": Never.CONFIGURATION_IMPORT, "config.import_upload": Never.CONFIGURATION_IMPORT,
        "config.import_apply": Never.CONFIGURATION_IMPORT, "config.import_cancel": Never.CONFIGURATION_IMPORT,
        "system.check": Never.SYSTEM_CHECK, "providers.register": Never.PROVIDER, "providers.update": Never.PROVIDER,
        "models.create": Never.MODEL_ROUTING, "models.update": Never.MODEL_ROUTING,
        "models.delete": Never.MODEL_ROUTING, "model_uses.set": Never.MODEL_ROUTING,
        "model_uses.clear": Never.MODEL_ROUTING, "allowed_profiles.replace": Never.MODEL_ROUTING,
        "model_modes.create": Never.MODEL_ROUTING, "model_modes.update": Never.MODEL_ROUTING,
        "model_modes.delete": Never.MODEL_ROUTING, "model_modes.copy": Never.MODEL_ROUTING,
        "model_modes.switch": Never.MODEL_ROUTING, "model_modes.save_current": Never.MODEL_ROUTING,
        "settings.allowed_profiles": Never.MODEL_ROUTING, "settings.gateway": Never.GATEWAY,
        "concurrency": Never.CONCURRENCY, "workspaces.discard": Never.WORKSPACE_DISCARD,
        "looper_task_gate_reply": Never.OPERATOR_CONVERSATION, "looper_confirm": Never.OPERATOR_CONVERSATION}


def test_every_import_section_is_known_and_a_clients_import_is_never():
    sections = set(CONFIG_IMPORT_DOCUMENT["properties"])
    assert sections == client_policy.IMPORT_SECTIONS | client_policy.IMPORT_METADATA
    for section in client_policy.IMPORT_SECTIONS:
        assert client_policy.import_refusal({"format": "looper-config/v5", section: []}) == never_message(
            Never.CONFIGURATION_IMPORT), section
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


@pytest.mark.parametrize("operation_id", sorted(_of(Class.AWAIT_REQUEST)))
def test_every_await_request_write_is_refused_for_the_operator(operation_id):
    assert _refusal(operation_id, {}) == MESSAGE
    assert _refusal(operation_id, {"task_id": "task-own"}) == MESSAGE


@pytest.mark.parametrize("operation_id", sorted(_of(Class.NEVER)))
def test_every_never_operation_is_refused_naming_what_it_changes_read_or_write(operation_id):
    message = never_message(POLICY[operation_id].what)
    assert message != MESSAGE and POLICY[operation_id].what.value in message
    for write in (True, False):
        assert _refusal(operation_id, {}, write=write) == message
        assert _refusal(operation_id, {"task_id": "task-own"}, write=write) == message


NEVER_FIELD_ROWS = [
    # (operation, a call carrying requestable fields and one NEVER field, what the refusal names)
    ("profiles.update", {"profile_id": "p", "fields": {"custom_prompt": "c", "model_id": "m"}}, Never.MODEL_ROUTING),
    ("profiles.update", {"profile_id": "p", "fields": {"name": "n", "runtime_id": None}}, Never.MODEL_ROUTING),
    ("profiles.create", {"name": "n", "custom_prompt": "c", "fallback_profile_id": "f"}, Never.MODEL_ROUTING),
    ("agent_profiles.update", {"profile": "p", "custom_prompt": "c", "model": "m"}, Never.MODEL_ROUTING),
    ("agent_settings.update_role", {"role": "worker", "values": {"harness_prompt": "h", "env": {}}},
     Never.ENVIRONMENT),
    ("agent_settings.update_system", {"values": {"harness_prompt": "h", "profile_id": "p"}}, Never.MODEL_ROUTING),
    ("project_agent_settings.update", {"project_id": "p", "values": {"max_concurrency": 2}}, Never.CONCURRENCY),
    ("settings.set", {"role": "worker", "values": {"harness_prompt": "h", "env": {"A": "b"}}}, Never.ENVIRONMENT),
    ("settings.waits", {"waits": {}, "gateway": {"enabled": True}}, Never.GATEWAY),
    ("schedule_admin.update", {"schedule_id": "s", "fields": {"requirement": "r", "command": "c"}}, Never.COMMAND),
    ("schedule_admin.create", {"project_id": "p", "fields": {"requirement": "r", "env_file": "f"}},
     Never.ENVIRONMENT),
    ("schedules.create", {"schedule": "s", "fields": {"requirement": "r", "gate_command": "g"}}, Never.COMMAND),
    ("schedules.update", {"schedule": "s", "fields": {"env": {}}}, Never.ENVIRONMENT),
    ("schedule_admin.reset_cursor", {"schedule_id": "s", "after": "2026-01-01T00:00:00Z"}, Never.SCHEDULE_CURSOR),
    ("managers.create", {"name": "n", "system_prompt": "s", "profile_id": "p"}, Never.MODEL_ROUTING),
    ("managers.update", {"manager_id": "m", "fields": {"system_prompt": "s", "profile_id": "p"}},
     Never.MODEL_ROUTING),
    ("project_admin.update", {"project_id": "p", "fields": {"background": "b", "wait_commands": []}}, Never.COMMAND),
    ("project_admin.create", {"name": "n", "background": "b", "wait_commands": []}, Never.COMMAND),
    ("projects.update", {"project": "p", "background": "b", "wait_commands": []}, Never.COMMAND),
    ("roles.update", {"role": "worker", "fields": {"system_prompt": "s", "extra_args": []}}, Never.COMMAND),
    ("tasks.agents", {"task_id": "task-own", "profiles": {}, "concurrency": {"worker": 9}}, Never.CONCURRENCY),
    ("tasks.create", {"requirement": "r", "project": {"name": "n", "wait_commands": []}}, Never.COMMAND),
]


@pytest.mark.parametrize(("operation_id", "arguments", "what"), NEVER_FIELD_ROWS,
                         ids=[f"{row[0]}-{row[2].name}" for row in NEVER_FIELD_ROWS])
def test_a_call_carrying_a_never_field_is_refused_whole_naming_its_class(stored, operation_id, arguments, what):
    assert _refusal(operation_id, arguments) == never_message(what)
    assert what.value in never_message(what) and "operator" in never_message(what)


@pytest.mark.parametrize(("operation_id", "arguments"), [
    ("profiles.update", {"profile_id": "p", "fields": {"custom_prompt": "c", "name": "n"}}),
    ("agent_settings.update_role", {"role": "worker", "values": {"harness_prompt": "h"}}),
    ("schedule_admin.update", {"schedule_id": "s", "fields": {"requirement": "r"}}),
    ("schedule_admin.reset_cursor", {"schedule_id": "s"}),
    ("project_admin.update", {"project_id": "p", "fields": {"background": "b"}}),
    ("tasks.create", {"requirement": "r", "project": {"name": "n", "background": "b"}}),
])
def test_without_a_never_field_the_same_operation_awaits_the_operator(stored, operation_id, arguments):
    assert _refusal(operation_id, arguments) == MESSAGE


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

    async def get_project(project_id, **_):
        return {"id": project_id, "name": "Example"} if project_id == "p1" else None

    monkeypatch.setattr(db_tasks, "get_task", get_task)
    monkeypatch.setattr(db_projects, "find_project_by_name", find_project_by_name)
    monkeypatch.setattr(db_projects, "get_project", get_project)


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
    # a task creation: a requirement, a title and an existing project only
    ("task_create", {"requirement": "r", "title": "t", "project": "Example"}, False),
    ("task_create", {"requirement": "r", "project": "Example"}, False),
    ("task_create", {"requirement": "r", "title": "t"}, True),  # no project: not judged its own
    ("task_create", {"requirement": "r", "title": "t", "project": "Another"}, True),  # creates a project
    ("task_create", {"requirement": "r", "title": "t", "project": "Example", "work_dir": "/w"}, True),
    ("task_create", {"requirement": "r", "title": "t", "project": "Example", "profiles": {"worker": "x"}}, True),
    *(("task_create", {"requirement": "r", "project": "Example", name: value}, True)
      for name, value in (("start", True), ("workflow", "w"), ("base", "main"), ("workspace_mode", "worktree"),
                          ("goal_id", "g"))),
    # start=false is the default for a client-created task: accepted as a no-op, but only the typed boolean False
    ("task_create", {"requirement": "r", "title": "t", "project": "Example", "start": False}, False),
    ("task_create", {"requirement": "r", "project": "Example", "start": False}, False),
    ("task_create", {"requirement": "r", "project": "Example", "start": "false"}, True),  # no string matching
    ("task_create", {"requirement": "r", "project": "Example", "start": 0}, True),  # 0 is not the boolean False
    ("task_create", {"requirement": "r", "project": "Example", "start": None}, True),
    # the no-op does not loosen any other field
    ("task_create", {"requirement": "r", "project": "Example", "start": False, "work_dir": "/w"}, True),
    ("tasks.create", {"requirement": "r", "project_id": "p1"}, False),
    ("tasks.create", {"requirement": "r", "project_id": "p2"}, True),
    ("tasks.create", {"requirement": "r"}, True),
    ("tasks.create", {"requirement": "r", "project": {"name": "n"}}, True),
    ("tasks.create", {"requirement": "r", "project": {"name": "n", "background": "b"}}, True),
    *(("tasks.create", {"requirement": "r", "project_id": "p1", name: value}, True)
      for name, value in (("profile_overrides", {}), ("config", {}), ("work_dir", "/w"), ("workflow", "w"),
                          ("base", "main"), ("workspace_mode", "worktree"), ("goal_id", "g"))),
    ("runtimes.probe", {"runtime_id": "rt"}, False),
    ("schedule_admin.reset_planner_session", {"schedule_id": "s"}, False),
    ("schedule_admin.reset_planner_session", {"schedule_id": "s", "requirement": "r"}, True),
])
def test_an_allowlisted_write_carries_only_its_own_arguments(stored, operation_id, arguments, refused):
    assert _refusal(operation_id, arguments) == (MESSAGE if refused else None)


def test_task_creation_normalizes_start_false_but_keeps_start_true_refused(stored):
    # A client-created task is never started, so start=false is the same as omitting start: both pass and the
    # task stays ready. start=true stays refused today (only an operator's own direct turn creates and starts in
    # one call); any non-boolean value is refused too, and the caller's arguments are never mutated.
    base = {"requirement": "r", "title": "t", "project": "Example"}
    assert _refusal("task_create", dict(base)) is None
    with_start_false = {**base, "start": False}
    assert _refusal("task_create", with_start_false) is None
    assert with_start_false["start"] is False  # normalization must not rewrite the caller's body
    assert _refusal("task_create", {**base, "start": True}) == MESSAGE
    for value in ("false", 0, 1, None):
        assert _refusal("task_create", {**base, "start": value}) == MESSAGE, value
    # an unrelated field alongside the no-op is still refused
    assert _refusal("task_create", {**base, "start": False, "work_dir": "/w"}) == MESSAGE
