"""What the "only the operator confirms" rule may be put on: an operation whose execution stays inside Looper's own
state. A stored request runs after the operator's confirmation without the outbound review that a client's own call
passes, so an operation that reaches outside must never carry the rule."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from looper.agents import api_v1
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import OPERATOR, SELF, TOOL_CLIENT_CONFIRM, ClientConfirm, ClientConfirmRule
from looper.agents.ops.levels import TOOL_LEVELS


def outside_violations(operations: Iterable[api_v1.Operation], tool_rules: Mapping[str, ClientConfirmRule],
                       tool_levels: Mapping[str, object]) -> list[str]:
    """Marked operations and tools whose level is not INSIDE (or depends on the call's arguments)."""
    found = [op.operation_id for op in operations
             if op.client_confirm.who is ClientConfirm.OPERATOR
             and (op.level is not ActionLevel.INSIDE or op.level_of is not None)]
    found += [name for name, rule in tool_rules.items()
              if rule.who is ClientConfirm.OPERATOR and tool_levels.get(name) is not ActionLevel.INSIDE]
    return found


def test_operator_rule_ops_are_inside() -> None:
    assert outside_violations(api_v1.operations(), TOOL_CLIENT_CONFIRM, TOOL_LEVELS) == []


def test_the_check_catches_an_operation_that_reaches_outside() -> None:
    # The same check on made-up entries: an external operation, one decided by its arguments, an undeclared tool.
    outside = api_v1.Operation("probe.send", "POST", "/api/v1/probe/send", "s", "s", {}, {}, level=ActionLevel.EXTERNAL,
                               client_confirm=OPERATOR())

    async def by_arguments(arguments):
        return ActionLevel.INSIDE

    conditional = api_v1.Operation("probe.maybe", "POST", "/api/v1/probe/maybe", "s", "s", {}, {},
                                   level_of=by_arguments, client_confirm=OPERATOR("x"))
    unmarked = api_v1.Operation("probe.other", "POST", "/api/v1/probe/other", "s", "s", {}, {},
                                level=ActionLevel.EXTERNAL, client_confirm=SELF)
    assert outside_violations([outside, conditional, unmarked], {"probe_tool": OPERATOR(), "inside_tool": OPERATOR()},
                              {"inside_tool": ActionLevel.INSIDE}) == ["probe.send", "probe.maybe", "probe_tool"]


EXPECTED_MARKED_OPERATIONS = {
    # Project background
    "project_admin.create": ["background"],
    "project_admin.update": ["background"],
    # Agent Profile custom prompt
    "profiles.update": ["custom_prompt"],
    "agent_profiles.update": ["custom_prompt"],
    # Project skills
    "project_skills.add": [],
    "project_skills.update": [],
    "project_skills.delete": [],
    # Manager create/update & templates
    "managers.create": [],
    "managers.update": [],
    "manager_templates.put": [],
    # Task requirement edits
    "tasks.requirement_update": [],
    "tasks.configure": ["requirement"],
    "task_update": ["requirement"],
    # Project knowledge
    "project_knowledge.add": [],
    "project_knowledge.update": [],
    "project_knowledge.confirm_draft": [],
    # Global role prompts
    "roles.reset_prompt": [],
    "roles.update": ["system_prompt"],
    "agent_settings.update_role": ["harness_prompt"],
}


def test_marked_operations_match_expected_catalog_and_openapi() -> None:
    from looper.agents.ops import client_policy

    ops = api_v1.operations()
    marked = {op.operation_id: sorted(op.client_confirm.fields)
              for op in ops if op.client_confirm.who is ClientConfirm.OPERATOR}
    assert marked == EXPECTED_MARKED_OPERATIONS
    assert set(TOOL_CLIENT_CONFIRM) == {"looper_task_update", "looper_agent_profiles"}
    assert TOOL_CLIENT_CONFIRM["looper_agent_profiles"].actions == frozenset({"update"})
    for op in ops:
        if op.operation_id in EXPECTED_MARKED_OPERATIONS:
            assert not op.operator_only, op.operation_id
            assert client_policy.requestable(op.operation_id), op.operation_id
            assert op.level is ActionLevel.INSIDE and op.level_of is None, op.operation_id
        if op.operator_only or (
            op.operation_id in client_policy.POLICY
            and client_policy.POLICY[op.operation_id].kind is client_policy.Class.NEVER
        ):
            assert op.client_confirm.who is ClientConfirm.SELF, op.operation_id
    # OpenAPI exposes x-looper-client-confirm on the exact marked set and nowhere else.
    doc = api_v1.document()
    openapi_marked = {}
    for methods in doc["paths"].values():
        for spec in methods.values():
            if "x-looper-client-confirm" in spec:
                openapi_marked[spec["operationId"]] = spec["x-looper-client-confirm"]
    assert openapi_marked == {
        op_id: {"who": "operator", "fields": fields}
        for op_id, fields in EXPECTED_MARKED_OPERATIONS.items()
    }
