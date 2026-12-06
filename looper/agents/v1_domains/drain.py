"""Operator-only restart admission controls in the system domain."""

from ..api_v1 import Operation, _array, _object, _STR, _NULL_STR, _INT, _BOOL
from ..drain import DrainScope, DrainWaitReason

DRAIN_POLL_TIMEOUT_SECONDS = 30.0

_RUN = _object({"worker_id": _STR, "task_id": _STR, "step": _STR, "role": _STR, "since": _STR,
                "keepable": _BOOL, "runtime_id": _NULL_STR, "runtime_type": _NULL_STR,
                "wait_reason": {"type": ["string", "null"],
                                "enum": [None, *(reason.value for reason in DrainWaitReason)]}},
               ["worker_id", "task_id", "step", "role", "since", "keepable", "wait_reason"],
               closed=True)
DRAIN = _object({"phase": {"type": "string", "enum": ["serving", "draining", "drained"]},
                 "scope": {"type": ["string", "null"], "enum": ["turns", "runs", None]},
                 "since": _NULL_STR, "deadline": _NULL_STR, "deadline_passed": _BOOL,
                 "waiting": _object({"runs": _array(_RUN), "manager_turns": _array(_STR),
                                     "planner_turns": _array(_STR), "gates": _INT, "waits": _INT,
                                     "consults": _INT, "starting": _INT}, closed=True)}, closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("system.drain", "POST", "/api/v1/system/drain", "Drain before a planned restart.",
              "Drain before a planned restart. Hold new turns and runs while drain_status is polled at least every 30 seconds; deadlines do not abort work.",
              _object({"scope": {"type": "string", "enum": ["turns", "runs"]},
                       "timeout_seconds": {"type": "number", "exclusiveMinimum": 0}},
                      ["scope"], closed=True), DRAIN, risk="write", operator_only=True,
              audit_operator=False),
    Operation("system.drain_status", "POST", "/api/v1/system/drain_status", "Read drain status and blockers.",
              "Read drain status and blockers. Renew the 30-second controller lease.", _object({}, closed=True), DRAIN, risk="read", operator_only=True),
    Operation("system.drain_cancel", "POST", "/api/v1/system/drain_cancel", "Cancel drain and resume admission.",
              "Cancel drain and resume admission. Resume held messages and runs.",
              _object({}, closed=True), DRAIN, risk="write",
              operator_only=True, audit_operator=False),
)


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "system.drain":
        return server._drain.begin(DrainScope(arguments["scope"]), arguments.get("timeout_seconds"),
                                   poll_timeout_seconds=DRAIN_POLL_TIMEOUT_SECONDS)
    if operation.operation_id == "system.drain_cancel":
        return server._drain.cancel()
    return server._drain.poll()
