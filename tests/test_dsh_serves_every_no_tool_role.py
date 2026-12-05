"""A role that needs only a launch with no tool is served by the DSH runtime.

``ROLE_CAPABILITIES`` is the one list of what each role needs. A role added there whose only tool-related need is
``NO_TOOLS`` (the advisor, its judge, the processor, the checks, the memory roles) must be runnable on a DSH profile,
so an installation that uses DSH alone needs no Claude Code profile for it. The test reads the list instead of
repeating role names: a new tool-less role fails here until DSH declares its result shape.
"""

from __future__ import annotations

import pytest

from looper.agents import runtimes
from looper.agents.profile_registry import servable_roles
from looper.agents.runtimes import Capability, ResultShape, adapter, dsh

DSH = adapter("dsh")


def _no_tool_roles() -> list[str]:
    return [role for role, needs in runtimes.ROLE_CAPABILITIES.items() if Capability.NO_TOOLS in needs]


def test_there_are_tool_less_roles_to_check():
    # Positive control: an empty list would make every assertion below pass without checking anything.
    assert {"advisor", "advice_check", "processor", "leads_check", "outbound_check", "memory_draft",
            "memory_retro"} <= set(_no_tool_roles())


def test_dsh_serves_every_role_that_needs_only_a_launch_with_no_tool():
    roles = _no_tool_roles()
    assert set(roles) <= set(runtimes.served_roles(DSH))
    assert set(roles) <= set(servable_roles(DSH.capabilities, "dsh"))
    for role in roles:
        assert runtimes.ROLE_CAPABILITIES[role] <= DSH.capabilities, role
        assert runtimes.serves_role(DSH, role), role


@pytest.mark.parametrize("mutation", ["no_capability", "no_reply_shape", "no_extraction_shape"])
def test_the_check_goes_red_when_dsh_stops_declaring_what_a_tool_less_role_needs(mutation):
    """Mutation evidence: dropping NO_TOOLS, or a result shape a tool-less role reads, leaves roles unserved."""
    capabilities, shapes = DSH.capabilities, DSH.result_shapes
    if mutation == "no_capability":
        capabilities = capabilities - {Capability.NO_TOOLS}
    elif mutation == "no_reply_shape":
        shapes = shapes - {ResultShape.REPLY_TEXT}
    else:
        shapes = shapes - {ResultShape.EXTRACTION}
    mutated = type("Mutated", (dsh.DshRuntime,), {"capabilities": capabilities, "result_shapes": shapes})()
    unserved = [role for role in _no_tool_roles()
                if not runtimes.serves_role(mutated, role)
                or not runtimes.ROLE_CAPABILITIES[role] <= mutated.capabilities]
    assert unserved, mutation
