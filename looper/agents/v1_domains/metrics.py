"""Operator-only reads of the task-quality and 4-dimension collaboration metrics."""

from ...db import collaboration_metrics as db_collab_metrics
from .. import metrics
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, OpError

DIFFICULTIES = ["routine", "hard", "critical"]
RESULTS = {}

_COLLAB_TASK_RES = _object(
    {
        "task_id": _STR,
        "project_id": _NULL_STR,
        "coordinator_mode": _STR,
        "status": _STR,
        "created_at": _NULL_STR,
        "completed_at": _NULL_STR,
        "delivery_speed": _OBJ,
        "collaboration_autonomy": _OBJ,
        "quality": _OBJ,
        "cost_efficiency": _OBJ,
    },
    ["task_id", "coordinator_mode", "status", "delivery_speed", "collaboration_autonomy", "quality", "cost_efficiency"],
)

_COLLAB_OVERVIEW_RES = _object(
    {
        "days": _INT,
        "project_id": _NULL_STR,
        "window": _OBJ,
        "sample_size": _INT,
        "low_sample": _BOOL,
        "overall": _OBJ,
        "by_mode": _OBJ,
    },
    ["days", "window", "sample_size", "low_sample", "overall", "by_mode"],
)

OPERATIONS = (
    Operation("metrics.task_outcomes", "POST", "/api/v1/metrics/task_outcomes",
        "Read task success, first-pass, review, cost and duration figures for a window.",
        "Read task success, first-pass, review, cost and duration figures for a window. "
        "The last N days are set against the 4N days before them; a ratio shows from 20 cases with its Wilson "
        "95% interval, else insufficient. An item that cannot be computed returns an error and the others answer. "
        "coverage_since is when records begin (nothing is backfilled); missing_attempts counts Worker runs since "
        "then with no attempt.",
        _object({"days": {"type": "integer", "minimum": 1, "maximum": 90, "default": 7},
                 "project": _STR, "profile": _STR, "difficulty": {"enum": DIFFICULTIES}}, [], closed=True),
        _object({"days": _INT, "window": _OBJ, "comparison_window": _OBJ, "filters": _OBJ,
                 "coverage_since": _NULL_STR, "missing_attempts": {"type": ["integer", "null"]},
                 "tasks": _OBJ, "steps": _OBJ, "reviews": _OBJ, "contract": _OBJ,
                 "failure_handling": _OBJ, "network_pause": _OBJ}, ["days", "window", "comparison_window", "filters", "coverage_since",
                 "missing_attempts", "tasks", "steps", "reviews", "contract"]),
        risk="read", operator_only=True,
        level=ActionLevel.INSIDE),  # reads only Looper's stored attempt and outcome records
    Operation("metrics.step_attempts", "POST", "/api/v1/metrics/step_attempts",
        "Read one task's steps and attempts with what each attempt cost.",
        "Read one task's steps and attempts with what each attempt cost. Costs are split first attempt and retry, "
        "Worker, review and advisor, per billing basis; planning and spend no attempt owns are listed apart and "
        "everything adds up to the task's cost. An unknown cost is null, never 0.",
        _object({"task_id": {"type": "string", "minLength": 1}}, closed=True),
        _object({"task_id": _STR, "status": _STR, "run_no": _INT, "coverage_since": _NULL_STR,
                 "missing_attempts": _INT, "steps": _array(), "summary": _OBJ, "costs": _OBJ}),
        risk="read", operator_only=True,
        level=ActionLevel.INSIDE),  # reads only Looper's stored attempt and run records
    Operation(
        "metrics.task_collaboration",
        "POST",
        "/api/v1/metrics/task_collaboration",
        "Read a task's 4-dimension collaboration efficiency scorecard.",
        "Read a task's 4-dimension collaboration efficiency scorecard. Zero LLM cost; covers delivery speed, "
        "peer autonomy, quality, and bounded coordination tax / cache efficiency.",
        _object({"task_id": {"type": "string", "minLength": 1}}, ["task_id"], closed=True),
        _COLLAB_TASK_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "metrics.collaboration_overview",
        "POST",
        "/api/v1/metrics/collaboration_overview",
        "Read 7d/30d collaboration efficiency overview with employee vs planner comparison.",
        "Read 7d/30d collaboration efficiency overview with employee vs planner comparison. Includes sample_size "
        "and low_sample guard when n < 10.",
        _object(
            {
                "days": {"type": "integer", "minimum": 1, "maximum": 90, "default": 7},
                "project_id": {"type": "string", "minLength": 1},
            },
            [],
            closed=True,
        ),
        _COLLAB_OVERVIEW_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


async def run(server, operation, arguments, principal, headers):
    del server, principal, headers
    op = operation.operation_id
    if op == "metrics.step_attempts":
        view = await metrics.task_attempts(arguments["task_id"])
        if view is None:
            raise OpError(ErrorCode.NOT_FOUND, f"no task {arguments['task_id']}")
        return view
    if op == "metrics.task_collaboration":
        card = await db_collab_metrics.task_collaboration(str(arguments["task_id"]))
        if card is None:
            raise OpError(ErrorCode.NOT_FOUND, f"no task {arguments['task_id']}")
        return card
    if op == "metrics.collaboration_overview":
        return await db_collab_metrics.collaboration_overview(
            days=int(arguments.get("days", 7)),
            project_id=arguments.get("project_id"),
        )
    return await metrics.compute(arguments.get("days", 7), metrics.Filters(
        arguments.get("project"), arguments.get("profile"), arguments.get("difficulty")))
