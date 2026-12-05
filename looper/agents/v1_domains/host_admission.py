"""Operator-only host admission controls, separate from agent-accessible chat settings."""

from ..action_levels import ActionLevel
from ..api_v1 import Operation, _INT, _STR, _object
from .. import host_admission, host_admission_settings

_LANES = ("interactive", "user_task", "recovery", "background")
_LANE_INTS = _object({lane: _INT for lane in _LANES}, closed=True)

VIEW = _object({
    "mode": {"type": "string", "enum": ["off", "observe", "enforce"]},
    "ncpu": _INT,
    "running": _INT,
    "waiting": _LANE_INTS,
    "would_hold": {"type": "object", "additionalProperties": _INT},
    "expired": _INT,
    "attention": _INT,
    "thresholds": _object({
        "load": _object({lane: {"type": "array", "items": {"type": "number"}} for lane in _LANES}, closed=True),
        "memory": _object({lane: {"type": "array", "items": {"type": "number"}} for lane in _LANES}, closed=True),
        "concurrency": _LANE_INTS,
    }, closed=True),
}, closed=True)

UPDATE_ARGS = _object({"mode": {"type": ["string", "null"], "enum": ["off", "observe", "enforce", None]}},
                      closed=True)
RELEASE_ARGS = _object({"owner": _STR}, closed=True)
RESULTS = {}
OPERATIONS = (
    Operation(
        "host_admission.get",
        "POST",
        "/api/v1/host_admission/get",
        "Read the host admission mode, waiters and observed would-hold counts.",
        "Read the host admission mode, waiters and observed would-hold counts. "
        "Disabled by default; operator only.",
        _object({}, closed=True),
        VIEW,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),  # reads only Looper's own scheduling state and host counters
    Operation(
        "host_admission.update",
        "POST",
        "/api/v1/host_admission/update",
        "Set the host admission mode (off, observe or enforce).",
        "Set the host admission mode (off, observe or enforce). Observe only counts what would be held and never "
        "delays a run; enforce queues heavy Worker, Reviewer, acceptance and wait-command starts, never Manager or "
        "Planner turns. Null or off restores the default and releases waiters.",
        UPDATE_ARGS,
        VIEW,
        risk="high",
        confirms=True,
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),  # changes only Looper's host scheduling switch
    Operation(
        "host_admission.release",
        "POST",
        "/api/v1/host_admission/release",
        "Release one host-admission waiter immediately, bypassing the host signals.",
        "Release one host-admission waiter immediately, bypassing the host signals. "
        "This is the operator override for a user task that asked for attention.",
        RELEASE_ARGS,
        VIEW,
        risk="high",
        confirms=True,
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),  # changes only Looper's in-memory admission gate
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id == "host_admission.release":
        return (f"Release the host-admission waiter {arguments['owner']} immediately, even while the host is still "
                "overloaded?")
    mode = arguments["mode"] or "off"
    return (f"Set {host_admission.SETTING_KEY} to {mode}? Observe only records would-hold counts; enforce delays "
            "heavy starts but never Manager or Planner turns. Off releases every waiter.")


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "host_admission.get":
        return host_admission_settings.view()
    if operation.operation_id == "host_admission.update":
        return await host_admission_settings.update(arguments["mode"])
    await host_admission.release(arguments["owner"])
    return host_admission_settings.view()
