"""Operator re-send of the parts of a long task body that were not delivered."""

from ..action_levels import ActionLevel
from ..api_v1 import Operation, _INT, _STR, _object
from ..ops import ErrorCode, OpError

_DESCRIPTION = (
    "Re-send the missing parts of a task's long body. "
    "Parts already sent stay put, and an unconfirmed part is not sent again. "
    "The task stays incomplete until the delivery finishes."
)

OPERATIONS = (
    Operation(
        "tasks.body_resend", "POST", "/api/v1/tasks/body_resend",
        "Re-send the missing parts of a task's long body.", _DESCRIPTION,
        _object({"task_id": {"type": "string", "minLength": 1}}, ["task_id"], closed=True),
        _object({"task_id": _STR, "state": _STR, "parts_sent": _INT, "parts_total": _INT,
                 "failed_message": {"type": ["string", "null"]},
                 "budget_seconds": {"type": ["number", "null"]},
                 "wind_down_seconds": {"type": ["number", "null"]},
                 "remaining_seconds": {"type": ["integer", "null"]},
                 "budget_exhausted": {"type": "boolean"}},
                ["task_id", "state", "parts_sent", "parts_total"], closed=True),
        risk="high", confirms=True, operator_only=True, level=ActionLevel.EXTERNAL,
    ),
)
RESULTS = {}


async def impact(server, operation, arguments, principal, headers):
    task_id = arguments.get("task_id") or "this task"
    return (f"Re-send the missing parts of task {task_id}'s long body to its original chat? "
            "Parts already sent are not sent again, and an unconfirmed part is not retried.")


async def run(server, operation, arguments, principal, headers):
    from .. import body_delivery
    from ..delivery_state import delivery_retry_after_seconds

    task_id = arguments["task_id"]
    try:
        record = await body_delivery.resend_missing(task_id)
    except LookupError:
        raise OpError(ErrorCode.NOT_FOUND, "task not found") from None
    except body_delivery.DeliverySuperseded as exc:
        raise OpError(ErrorCode.CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    return {"task_id": task_id, "state": record.state.value, "parts_sent": record.parts_sent,
            "parts_total": record.parts_total, "failed_message": record.failed_message,
            "budget_seconds": record.budget_seconds, "wind_down_seconds": record.wind_down_seconds,
            "remaining_seconds": delivery_retry_after_seconds(record),
            "budget_exhausted": record.budget_exhausted}
