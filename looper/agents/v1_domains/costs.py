"""Result contracts for the existing costs Tool and the read-only token & spend analytics API."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from ...db import llm_records as db_llm_records, projects as db_projects
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _STR, _NULL_STR, _INT
from ..ops import ErrorCode, OpError
from ..ops.config import _moment, project_named
from ..overview import local_midnight
from ..run_usage import CostStatus

_NUMBER = {"type": "number"}
_NULL_NUMBER = {"type": ["number", "null"]}
_COST_STATUS = {"type": "string", "enum": [state.value for state in CostStatus]}

TASK_MODEL_COST = _object({
    "model": _NULL_STR, "cost_status": _COST_STATUS, "cost_usd": {"type": ["number", "null"]},
    **{key: _INT for key in ("runs", "running", "unpriced_runs", "interrupted_runs", "input_tokens",
                             "output_tokens", "cache_read_tokens", "cache_creation_tokens", "cache_reported_runs",
                             "cache_missing_runs", "cache_hit_prompt_tokens", "cache_hit_read_tokens")}},
    ["model", "cost_status", "cost_usd", "runs", "running", "unpriced_runs", "interrupted_runs", "input_tokens",
     "output_tokens", "cache_read_tokens", "cache_creation_tokens", "cache_reported_runs",
     "cache_missing_runs", "cache_hit_prompt_tokens", "cache_hit_read_tokens"], closed=True)

TASK_COST = _object({
    "cost_status": _COST_STATUS, "unknown_models": _array(_STR), "cost_usd": _NUMBER, "runs": _INT, "running": _INT, "unpriced_runs": _INT,
    "equivalent_runs": _INT, "provider_price_runs": _INT,
    "by_role": _object({role: _object({"cost_usd": _NUMBER, "runs": _INT}, closed=True)
                        for role in ("planner", "worker", "reviewer", "consult")},
                       ["planner", "worker", "reviewer"], closed=True),
    "by_model": _array(TASK_MODEL_COST), "manager_by_model": _array(TASK_MODEL_COST)},
    ["cost_status", "unknown_models", "cost_usd", "runs", "running", "unpriced_runs", "by_role", "by_model", "manager_by_model"], closed=True)

SPEND_SUMMARY = _object({
    "cost_status": _COST_STATUS, "provider_priced_usd": _NUMBER, "equivalent_usd": _NUMBER,
    "runs": _INT, "running": _INT, "unpriced_runs": _INT},
    ["cost_status", "provider_priced_usd", "equivalent_usd", "runs", "running", "unpriced_runs"], closed=True)

_TASK = _object({"task_id": _STR, "name": _STR, "status": _STR, "cost": TASK_COST, "note": _STR}, closed=True)
_RANGE = {"since": _NULL_STR, "until": _NULL_STR, "total": SPEND_SUMMARY, "note": _STR}
_PROJECT = _object({**_RANGE, "project": _STR,
    "tasks": _array(_object({"task_id": _STR, "name": _STR, "provider_priced_usd": _NUMBER,
                             "equivalent_usd": _NUMBER, "runs": _INT, "cost_status": _COST_STATUS}, closed=True)),
    "more_tasks": _INT}, closed=True)
_GLOBAL = _object({**_RANGE,
    "projects": _array(_object({"project": _NULL_STR, "provider_priced_usd": _NUMBER,
                                "equivalent_usd": _NUMBER, "runs": _INT, "tasks": _INT, "cost_status": _COST_STATUS}, closed=True)),
    "note_projects": _STR}, closed=True)

RESULTS = {"costs": {"oneOf": [_TASK, _PROJECT, _GLOBAL]}}

ANALYTICS_PERIODS = ("today", "24h", "7d", "30d", "this_month", "all")
ANALYTICS_SORTS = ("cost", "tokens", "runs", "recent")

_ANALYTICS_METRICS_PROPERTIES = {
    "runs": _INT,
    "running": _INT,
    "unpriced_runs": _INT,
    "cost_status": _COST_STATUS,
    "provider_priced_usd": _NUMBER,
    "equivalent_usd": _NUMBER,
    "total_usd": _NUMBER,
    "input_tokens": _INT,
    "output_tokens": _INT,
    "cache_read_tokens": _INT,
    "cache_creation_tokens": _INT,
    "total_tokens": _INT,
    "cache_reported_runs": _INT,
    "cache_hit_prompt_tokens": _INT,
    "cache_hit_read_tokens": _INT,
}

ANALYTICS_METRICS = _object(_ANALYTICS_METRICS_PROPERTIES, closed=True)
ANALYTICS_PROJECT = _object({
    "project_id": _STR,
    "project_name": _NULL_STR,
    "project_task_budget_usd": _NULL_NUMBER,
    "tasks_count": _INT,
    **_ANALYTICS_METRICS_PROPERTIES,
}, closed=True)
ANALYTICS_TASK = _object({
    "task_id": _STR,
    "name": _STR,
    "status": _STR,
    "project_id": _NULL_STR,
    "project_name": _NULL_STR,
    "last_run_at": _NULL_STR,
    "task_budget_usd": _NULL_NUMBER,
    "own_budget_usd": _NULL_NUMBER,
    "all_time_spent_usd": _NUMBER,
    **_ANALYTICS_METRICS_PROPERTIES,
}, closed=True)
ANALYTICS_REQUEST = _object({
    "period": {"type": "string", "enum": list(ANALYTICS_PERIODS),
               "description": "Preset window (default 7d when since and until are omitted)."},
    "since": {"type": "string",
              "description": "Start day (YYYY-MM-DD) or ISO-8601 timestamp, inclusive."},
    "until": {"type": "string",
              "description": "End day (YYYY-MM-DD, whole day included) or ISO-8601 timestamp, exclusive."},
    "project_id": {"type": "string", "minLength": 1, "description": "Filter by project id."},
    "project": {"type": "string", "minLength": 1,
                "description": "Filter by project name (mutually exclusive with project_id)."},
    "search": {"type": "string",
               "description": "Case-insensitive substring match on task id, title, goal, requirement, or project name."},
    "sort_by": {"type": "string", "enum": list(ANALYTICS_SORTS), "default": "cost",
                "description": "Task ordering: cost, tokens, runs, or recent."},
    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50,
              "description": "Maximum number of tasks to return (1..200)."},
    "offset": {"type": "integer", "minimum": 0, "default": 0,
               "description": "Pagination offset into the matching task list (>= 0)."},
}, [], closed=True)
ANALYTICS_RESULT = _object({
    "since": _NULL_STR,
    "until": _NULL_STR,
    "project_id": _NULL_STR,
    "project_name": _NULL_STR,
    "total": ANALYTICS_METRICS,
    "unassigned": ANALYTICS_METRICS,
    "projects": _array(ANALYTICS_PROJECT),
    "tasks": _array(ANALYTICS_TASK),
    "total_tasks": _INT,
    "more_tasks": _INT,
}, closed=True)

OPERATIONS = (
    Operation(
        "cost_analytics",
        "POST",
        "/api/v1/costs/analytics",
        "Read token usage and spend analytics by time range, project, and task.",
        "Read token usage and spend analytics by time range, project, and task. "
        "Aggregates over a preset period or custom [since, until) window, broken down by total, "
        "unassigned runs, projects, and tasks with all-time task budget progress.",
        ANALYTICS_REQUEST,
        ANALYTICS_RESULT,
        risk="read",
        level=ActionLevel.INSIDE,
    ),
)


def _analytics_range(arguments: Mapping[str, Any]) -> tuple[datetime | None, datetime | None]:
    period = arguments.get("period")
    raw_since = arguments.get("since")
    raw_until = arguments.get("until")
    if period is not None and (raw_since is not None or raw_until is not None):
        raise OpError(ErrorCode.INVALID, "give period, or since and until, not both")
    if raw_since is not None or raw_until is not None:
        since = _moment(raw_since, "since", end=False) if raw_since is not None else None
        until = _moment(raw_until, "until", end=True) if raw_until is not None else None
        if since is not None and until is not None and until <= since:
            raise OpError(ErrorCode.INVALID, "until must be after since")
        return since, until
    effective = period if period is not None else "7d"
    if effective == "all":
        return None, None
    if effective == "24h":
        return datetime.now().astimezone() - timedelta(hours=24), None
    today = local_midnight()
    if effective == "today":
        return today, None
    if effective == "7d":
        return datetime.combine(today.date() - timedelta(days=7), datetime.min.time()).astimezone(), None
    if effective == "30d":
        return datetime.combine(today.date() - timedelta(days=30), datetime.min.time()).astimezone(), None
    if effective == "this_month":
        return datetime.combine(today.date().replace(day=1), datetime.min.time()).astimezone(), None
    raise OpError(ErrorCode.INVALID, f"unknown period {effective!r}")


async def run(server: Any, operation: Operation, arguments: Mapping[str, Any],
              principal: Any, headers: Mapping[str, str]) -> dict[str, Any]:
    since, until = _analytics_range(arguments)
    project_id = arguments.get("project_id")
    project_arg = arguments.get("project")
    if project_id is not None and project_arg is not None:
        raise OpError(ErrorCode.INVALID, "give project_id or project, not both")
    project_name: str | None = None
    if project_arg is not None:
        project = await project_named(project_arg)
        project_id = project["id"]
        project_name = project["name"]
    elif project_id is not None:
        project = await db_projects.get_project(project_id)
        if project is None:
            raise OpError(ErrorCode.NOT_FOUND, f"no project {project_id!r}")
        project_name = project["name"]

    analytics = await db_llm_records.spend_analytics(
        since,
        until,
        project_id=project_id,
        search=arguments.get("search"),
        sort_by=arguments.get("sort_by", "cost"),
        limit=arguments.get("limit", 50),
        offset=arguments.get("offset", 0),
    )
    return {
        "since": since.isoformat() if since is not None else None,
        "until": until.isoformat() if until is not None else None,
        "project_id": project_id,
        "project_name": project_name,
        **analytics,
    }
