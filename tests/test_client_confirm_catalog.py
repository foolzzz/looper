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


def test_nothing_real_is_marked_yet() -> None:
    # This change stores and confirms requests; marking the real entry points is a separate change.
    assert TOOL_CLIENT_CONFIRM == {}
    assert [op.operation_id for op in api_v1.operations() if op.client_confirm.who is ClientConfirm.OPERATOR] == []
