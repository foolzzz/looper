"""An API client may not make eight kinds of change for now; the operator may, and other client calls are unchanged."""

import asyncio
from types import SimpleNamespace

import pytest

from looper.agents import api_v1, config_imports
from looper.agents.ops import ErrorCode, OpError, Risk, Tool, client_stopgap
from looper.agents.ops.clients import ClientOps

CLIENT = api_v1.Principal("client", "client-a", "Client A")
MESSAGE = "This change needs the operator: use the dashboard, or the CLI with the operator token."

# (operation or tool name, arguments the entry point passes to ClientOps.call); one row per entry point.
REFUSED = [
    # 1 project background
    ("looper_projects", {"action": "create", "name": "p", "background": "b"}),
    ("looper_projects", {"action": "update", "project": "p", "background": "b"}),
    ("project_admin.create", {"fields": {"name": "p", "background": "b"}}),
    ("project_admin.update", {"project_id": "p", "fields": {"background": "b"}}),
    ("tasks.create", {"project": {"name": "p", "background": "b"}, "requirement": "r"}),
    # 2 Agent Profile custom prompt
    ("looper_agent_profiles", {"action": "create", "name": "a", "custom_prompt": "x"}),
    ("looper_agent_profiles", {"action": "update", "profile": "a", "custom_prompt": "x"}),
    ("profiles.create", {"name": "a", "custom_prompt": "x"}),
    ("profiles.update", {"profile_id": "a", "custom_prompt": "x"}),
    # 3 project skills
    ("project_skills.add", {"project_id": "p", "name": "s", "content": "c"}),
    ("project_skills.update", {"project_id": "p", "name": "s", "content": "c"}),
    ("project_skills.delete", {"project_id": "p", "name": "s"}),
    # 4, 5 managers
    ("managers.create", {"name": "m"}),
    ("managers.update", {"manager_id": "m", "fields": {"system_prompt": "x"}}),
    # 6 task requirement
    ("tasks.requirement_update", {"task_id": "t", "requirement": "r"}),
    ("tasks.configure", {"task_id": "t", "requirement": "r"}),
    ("looper_task_update", {"task_id": "t", "requirement": "r"}),
    # 7 project knowledge
    ("project_knowledge.add", {"project_id": "p", "document": {"title": "d", "content": "c"}}),
    ("project_knowledge.update", {"document_id": "d", "fields": {"content": "c"}}),
    ("project_knowledge.confirm_draft", {"draft_id": "d", "fields": {"content": "c"}}),
    # 8 manager templates
    ("manager_templates.put", {"manager_id": "m", "template": {"key": "k"}}),
]

# Unrelated client writes, and the same operations without the guarded field.
ALLOWED = [
    ("looper_projects", {"action": "update", "project": "p", "description": "d"}),
    ("looper_projects", {"action": "create", "name": "p"}),
    ("looper_agent_profiles", {"action": "update", "profile": "a", "effort": "high"}),
    ("looper_task_update", {"task_id": "t", "title": "t"}),
    ("tasks.configure", {"task_id": "t", "work_dir": "/x"}),
    ("tasks.create", {"project_id": "p", "requirement": "r"}),
    ("tasks.move", {"task_id": "t", "project_id": "p"}),
    ("project_admin.update", {"project_id": "p", "fields": {"description": "d"}}),
    ("manager_templates.delete", {"manager_id": "m", "key": "k"}),
    ("looper_task_control", {"task_id": "t", "action": "pause"}),
]


def _ops(ran: list):
    return ClientOps(SimpleNamespace(runtime_root=None), tools=())


def _call(principal, name, arguments, ran):
    async def run(call):
        ran.append(dict(call.arguments))
        return {"done": True}

    def anything(schema, raw):
        return dict(raw)

    tool = Tool(name=name, description="d", schema={"type": "object"}, risk=Risk.WRITE, run=run)
    return asyncio.run(_ops(ran).call(principal, "s", name, arguments, tool=tool, validator=anything))


@pytest.mark.parametrize(("name", "arguments"), REFUSED)
def test_client_is_refused_and_nothing_is_pending_or_applied(name, arguments):
    ran: list = []
    ops = _ops(ran)

    async def go():
        async def run(call):
            ran.append(dict(call.arguments))
            return {}

        tool = Tool(name=name, description="d", schema={"type": "object"}, risk=Risk.HIGH, run=run,
                    escalate=lambda call: asyncio.sleep(0, "impact"))
        return await ops.call(CLIENT, "s", name, arguments, tool=tool, validator=lambda schema, raw: dict(raw))

    answer = asyncio.run(go())
    assert answer["status"] == "error"
    assert answer["error"]["code"] == ErrorCode.FORBIDDEN.value
    assert answer["error"]["message"] == MESSAGE
    assert ran == []  # nothing applied
    assert not ops._pending  # and no pending item for the client to confirm


@pytest.mark.parametrize(("name", "arguments"), REFUSED)
def test_operator_is_not_refused(name, arguments):
    ran: list = []
    answer = _call(api_v1.OPERATOR, name, arguments, ran)
    assert answer["status"] == "ok"
    assert ran == [arguments]


@pytest.mark.parametrize(("name", "arguments"), ALLOWED)
def test_other_client_calls_still_work(name, arguments):
    ran: list = []
    answer = _call(CLIENT, name, arguments, ran)
    assert answer["status"] == "ok"
    assert ran == [arguments]


def test_every_listed_operation_exists_in_the_catalog():
    known = set()
    for op in api_v1.operations():
        known.update({op.operation_id, op.tool} - {None})
    names = set(client_stopgap.ALWAYS) | set(client_stopgap.WITH_FIELD)
    assert names <= known, sorted(names - known)


def test_the_eight_operations_all_refuse_with_the_message():
    for name in ("managers.create", "managers.update", "tasks.requirement_update", "project_knowledge.add",
                 "manager_templates.put", "project_skills.add"):
        assert client_stopgap.refusal(name, {}) == MESSAGE
    assert client_stopgap.refusal("looper_projects", {"action": "update", "background": ""}) == MESSAGE
    assert client_stopgap.refusal("looper_agent_profiles", {"action": "create", "custom_prompt": ""}) == MESSAGE


@pytest.mark.parametrize("document", [
    {"profiles": [{"name": "a", "custom_prompt": "x"}]},
    {"projects": [{"name": "p", "background": "b"}]},
    {"projects": [{"name": "p", "knowledge": [{"title": "d"}]}]},
    {"projects": [{"name": "p", "items": [{"kind": "skill", "name": "s"}]}]},
])
def test_client_configuration_import_is_refused(document):
    with pytest.raises(OpError) as raised:
        asyncio.run(config_imports.authorize(document, "client"))
    assert raised.value.code is ErrorCode.FORBIDDEN
    assert str(raised.value) == MESSAGE
    assert asyncio.run(config_imports.authorize(document, "operator")) == document


def test_client_configuration_import_without_those_changes_is_unchanged():
    document = {"profiles": [{"name": "a", "custom_prompt": ""}],
                "projects": [{"name": "p", "background": "", "knowledge": [], "items": []}]}
    assert asyncio.run(config_imports.authorize(document, "client")) == document
