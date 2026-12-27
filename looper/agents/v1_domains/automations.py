"""Event-driven Automations, --precheck gating, and watch-pr API (``/api/v1/automations/*``)."""

from __future__ import annotations

from ...db import automations as db_automations
from .. import automations as automation_engine
from .. import watch_pr_automation
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}
_NULL_INT = {"type": ["integer", "null"]}
_KIND = {"type": "string", "enum": sorted(db_automations.VALID_KINDS)}
_EVENT_SOURCE = {"type": ["string", "null"], "enum": [*sorted(db_automations.VALID_EVENT_SOURCES), None]}
_RUN_STATUS = {"type": "string", "enum": sorted(db_automations.VALID_RUN_STATUSES)}

AUTOMATION_VIEW = _object(
    {
        "automation_id": _STR,
        "name": _STR,
        "kind": _KIND,
        "enabled": _BOOL,
        "manager_id": _STR,
        "project_id": _NULL_STR,
        "cron": _NULL_STR,
        "timezone": _STR,
        "event_source": _EVENT_SOURCE,
        "event_filter": _OBJ,
        "precheck_command": _NULL_STR,
        "precheck_timeout_sec": _INT,
        "precheck_work_dir": _STR,
        "subject_key_template": _STR,
        "once": _BOOL,
        "deadline_at": _NULL_STR,
        "fired_once_at": _NULL_STR,
        "target_session_key": _NULL_STR,
        "origin_dispatch_id": _NULL_STR,
        "work_item_id": _NULL_STR,
        "prompt_template": _STR,
        "entity_ref": _NULL_STR,
        "max_fix_attempts": _INT,
        "fix_attempts_used": _INT,
        "who_can_ask": _array(_STR),
        "owner_gate": _BOOL,
        "next_fire_at": _NULL_STR,
        "last_fired_at": _NULL_STR,
        "metadata": _OBJ,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

AUTOMATION_RUN_VIEW = _object(
    {
        "run_id": _STR,
        "automation_id": _STR,
        "subject_key": _STR,
        "status": _RUN_STATUS,
        "trigger_reason": _STR,
        "folded_count": _INT,
        "folded_events": _array(_OBJ),
        "precheck_exit_code": _NULL_INT,
        "precheck_stdout_tail": _STR,
        "precheck_stderr_tail": _STR,
        "llm_tokens_used": _INT,
        "target_ref": _STR,
        "error": _STR,
        "started_at": _NULL_STR,
        "finished_at": _NULL_STR,
    },
    closed=True,
)

WATCH_PR_COMPANION_VIEW = _object(
    {
        "watch_id": _STR,
        "manager_id": _STR,
        "entity_kind": _STR,
        "entity_ref": _STR,
        "state": _STR,
        "max_attempts": _INT,
    },
    closed=True,
)

SCHEMAS = {
    "AutomationDefinition": AUTOMATION_VIEW,
    "AutomationRun": AUTOMATION_RUN_VIEW,
    "WatchPRCompanion": WATCH_PR_COMPANION_VIEW,
}
RESULTS: dict[str, dict] = {}


def _op(
    action: str,
    summary: str,
    description: str,
    request: dict,
    result: dict,
    *,
    risk: str = "write",
    level: ActionLevel = ActionLevel.INSIDE,
    operator_only: bool = True,
) -> Operation:
    return Operation(
        f"automations.{action}",
        "POST",
        f"/api/v1/automations/{action}",
        summary,
        description,
        request,
        result,
        risk=risk,
        operator_only=operator_only,
        level=level,
    )


OPERATIONS = (
    _op(
        "create",
        "Create a cron, event, watch_pr, or one-shot automation.",
        "Create a cron, event, watch_pr, or one-shot automation. Supports optional --precheck gating. Operator only.",
        _object(
            {
                "name": _NON_EMPTY,
                "kind": _KIND,
                "enabled": _BOOL,
                "manager_id": _STR,
                "project_id": _NULL_STR,
                "cron": _NULL_STR,
                "timezone": _STR,
                "event_source": _EVENT_SOURCE,
                "event_filter": _OBJ,
                "precheck_command": _NULL_STR,
                "precheck_timeout_sec": {"type": "integer", "minimum": 1, "maximum": 300},
                "precheck_work_dir": _STR,
                "subject_key_template": _STR,
                "once": _BOOL,
                "deadline_at": _NULL_STR,
                "target_session_key": _NULL_STR,
                "origin_dispatch_id": _NULL_STR,
                "work_item_id": _NULL_STR,
                "prompt_template": _STR,
                "entity_ref": _NULL_STR,
                "max_fix_attempts": {"type": "integer", "minimum": 1, "maximum": 10},
                "who_can_ask": _array(_STR),
                "owner_gate": _BOOL,
                "metadata": _OBJ,
            },
            ["name", "kind"],
            closed=True,
        ),
        _object({"automation": AUTOMATION_VIEW}, closed=True),
        risk="write",
        level=ActionLevel.MACHINE,
        operator_only=True,
    ),
    _op(
        "list",
        "List automations with optional kind, enabled, manager, and project filters.",
        "List automations with optional kind, enabled, manager, and project filters.",
        _object(
            {
                "kind": _KIND,
                "enabled": _BOOL,
                "manager_id": _STR,
                "project_id": _STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object({"automations": _array(AUTOMATION_VIEW)}, closed=True),
        risk="read",
        level=ActionLevel.INSIDE,
        operator_only=False,
    ),
    _op(
        "get",
        "Fetch one automation and its 20 most recent runs.",
        "Fetch one automation and its 20 most recent runs.",
        _object({"automation_id": _NON_EMPTY}, ["automation_id"], closed=True),
        _object(
            {
                "automation": AUTOMATION_VIEW,
                "runs": _array(AUTOMATION_RUN_VIEW),
            },
            closed=True,
        ),
        risk="read",
        level=ActionLevel.INSIDE,
        operator_only=False,
    ),
    _op(
        "update",
        "Update an automation's trigger rules, precheck command, sender allowlist, or enabled state.",
        "Update an automation's trigger rules, precheck command, sender allowlist, or enabled state. Operator only.",
        _object(
            {
                "automation_id": _NON_EMPTY,
                "name": _NON_EMPTY,
                "enabled": _BOOL,
                "project_id": _NULL_STR,
                "cron": _NULL_STR,
                "timezone": _STR,
                "event_source": _EVENT_SOURCE,
                "event_filter": _OBJ,
                "precheck_command": _NULL_STR,
                "precheck_timeout_sec": {"type": "integer", "minimum": 1, "maximum": 300},
                "precheck_work_dir": _STR,
                "subject_key_template": _STR,
                "once": _BOOL,
                "deadline_at": _NULL_STR,
                "target_session_key": _NULL_STR,
                "origin_dispatch_id": _NULL_STR,
                "work_item_id": _NULL_STR,
                "prompt_template": _STR,
                "entity_ref": _NULL_STR,
                "max_fix_attempts": {"type": "integer", "minimum": 1, "maximum": 10},
                "who_can_ask": _array(_STR),
                "owner_gate": _BOOL,
                "metadata": _OBJ,
            },
            ["automation_id"],
            closed=True,
        ),
        _object({"automation": AUTOMATION_VIEW}, closed=True),
        risk="write",
        level=ActionLevel.MACHINE,
        operator_only=True,
    ),
    _op(
        "delete",
        "Delete an automation and its run history.",
        "Delete an automation and its run history. Operator only.",
        _object({"automation_id": _NON_EMPTY}, ["automation_id"], closed=True),
        _object({"deleted": _STR}, closed=True),
        risk="high",
        level=ActionLevel.INSIDE,
        operator_only=True,
    ),
    _op(
        "trigger",
        "Manually trigger an automation immediately.",
        "Manually trigger an automation immediately. Optionally bypasses --precheck. Operator only.",
        _object(
            {
                "automation_id": _NON_EMPTY,
                "subject_key": _STR,
                "event_payload": _OBJ,
                "skip_precheck": _BOOL,
            },
            ["automation_id"],
            closed=True,
        ),
        _object(
            {
                "run": AUTOMATION_RUN_VIEW,
                "folded": _BOOL,
                "skipped": _BOOL,
            },
            closed=True,
        ),
        risk="write",
        level=ActionLevel.MACHINE,
        operator_only=True,
    ),
    _op(
        "runs_list",
        "List automation run history including precheck skips and folded counts.",
        "List automation run history including precheck skips and folded counts.",
        _object(
            {
                "automation_id": _STR,
                "status": _RUN_STATUS,
                "subject_key": _STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object({"runs": _array(AUTOMATION_RUN_VIEW)}, closed=True),
        risk="read",
        level=ActionLevel.INSIDE,
        operator_only=False,
    ),
    _op(
        "watch_pr",
        "Register or update a watch-pr automation and companion entity_watches row.",
        "Register or update a watch-pr automation and companion entity_watches row. Binds a GitHub PR to its original worker dispatch, sender allowlist, and 2-attempt circuit breaker. Operator only.",
        _object(
            {
                "entity_ref": _NON_EMPTY,
                "manager_id": _STR,
                "project_id": _NULL_STR,
                "name": _STR,
                "origin_dispatch_id": _NULL_STR,
                "task_id": _NULL_STR,
                "target_session_key": _NULL_STR,
                "work_item_id": _NULL_STR,
                "max_fix_attempts": {"type": "integer", "minimum": 1, "maximum": 10},
                "who_can_ask": _array(_STR),
                "owner_gate": _BOOL,
                "pr_author": _NULL_STR,
                "bot_allowlist": _array(_STR),
                "precheck_command": _NULL_STR,
                "precheck_timeout_sec": {"type": "integer", "minimum": 1, "maximum": 300},
                "precheck_work_dir": _STR,
            },
            ["entity_ref"],
            closed=True,
        ),
        _object(
            {
                "automation": AUTOMATION_VIEW,
                "watch": WATCH_PR_COMPANION_VIEW,
                "created": _BOOL,
            },
            closed=True,
        ),
        risk="write",
        level=ActionLevel.INSIDE,
        operator_only=True,
    ),
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id == "automations.delete":
        return f"Delete automation {arguments.get('automation_id', '')!r} and its run history?"
    return None


def _raise_error(exc: Exception) -> None:
    if isinstance(exc, automation_engine.AutomationError):
        code_map = {
            "not_found": ErrorCode.NOT_FOUND,
            "conflict": ErrorCode.CONFLICT,
        }
        raise PublicOpError(code_map.get(exc.code, ErrorCode.INVALID), str(exc)) from None
    if isinstance(exc, ValueError):
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
    raise exc


def _project_watch(watch: dict) -> dict:
    return {
        "watch_id": str(watch.get("watch_id") or ""),
        "manager_id": str(watch.get("manager_id") or ""),
        "entity_kind": str(watch.get("entity_kind") or ""),
        "entity_ref": str(watch.get("entity_ref") or ""),
        "state": str(watch.get("state") or ""),
        "max_attempts": int(watch.get("max_attempts", 2)),
    }


async def run(server, operation, arguments, principal, headers):
    action = operation.operation_id.rsplit(".", 1)[1]
    engine = getattr(server, "_automation_engine", None) if server is not None else None
    if engine is None:
        broadcaster = getattr(server, "_broadcaster", None) if server is not None else None
        engine = automation_engine.AutomationEngine(broadcaster=broadcaster)

    try:
        if action == "create":
            kind = arguments["kind"]
            cron_expr = arguments.get("cron")
            tz_name = arguments.get("timezone", "UTC")
            next_fire = None
            if kind == "cron":
                if not cron_expr:
                    raise ValueError("cron expression is required when kind='cron'")
                next_fire = automation_engine.compute_next_fire_at(cron_expr, tz_name)
            row = await db_automations.create_automation(
                name=arguments["name"],
                kind=kind,
                enabled=arguments.get("enabled", True),
                manager_id=arguments.get("manager_id", "manager"),
                project_id=arguments.get("project_id"),
                cron=cron_expr,
                timezone_name=tz_name,
                event_source=arguments.get("event_source"),
                event_filter=arguments.get("event_filter"),
                precheck_command=arguments.get("precheck_command"),
                precheck_timeout_sec=arguments.get("precheck_timeout_sec", 30),
                precheck_work_dir=arguments.get("precheck_work_dir", ""),
                subject_key_template=arguments.get("subject_key_template", ""),
                once=arguments.get("once", False),
                deadline_at=arguments.get("deadline_at"),
                target_session_key=arguments.get("target_session_key"),
                origin_dispatch_id=arguments.get("origin_dispatch_id"),
                work_item_id=arguments.get("work_item_id"),
                prompt_template=arguments.get("prompt_template", ""),
                entity_ref=arguments.get("entity_ref"),
                max_fix_attempts=arguments.get("max_fix_attempts", 2),
                who_can_ask=arguments.get("who_can_ask"),
                owner_gate=arguments.get("owner_gate", True),
                next_fire_at=next_fire,
                metadata=arguments.get("metadata"),
            )
            return {"automation": row}

        if action == "list":
            rows = await db_automations.list_automations(
                kind=arguments.get("kind"),
                enabled=arguments.get("enabled"),
                manager_id=arguments.get("manager_id"),
                project_id=arguments.get("project_id"),
                limit=arguments.get("limit", 100),
            )
            return {"automations": rows}

        if action == "get":
            row = await db_automations.get_automation(arguments["automation_id"])
            if row is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, f"automation not found: {arguments['automation_id']!r}")
            runs = await db_automations.list_runs(automation_id=row["automation_id"], limit=20)
            return {"automation": row, "runs": runs}

        if action == "update":
            aid = arguments["automation_id"]
            existing = await db_automations.get_automation(aid)
            if existing is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, f"automation not found: {aid!r}")
            fields = {k: v for k, v in arguments.items() if k != "automation_id"}
            if "cron" in fields or "timezone" in fields:
                cron_expr = fields.get("cron", existing.get("cron"))
                tz_name = fields.get("timezone", existing.get("timezone") or "UTC")
                if existing["kind"] == "cron" and cron_expr:
                    fields["next_fire_at"] = automation_engine.compute_next_fire_at(cron_expr, tz_name)
            row = await db_automations.update_automation(aid, **fields)
            if row is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, f"automation not found: {aid!r}")
            return {"automation": row}

        if action == "delete":
            deleted = await db_automations.delete_automation(arguments["automation_id"])
            if deleted is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, f"automation not found: {arguments['automation_id']!r}")
            return {"deleted": deleted["automation_id"]}

        if action == "trigger":
            outcome = await engine.run_now(
                arguments["automation_id"],
                subject_key=arguments.get("subject_key"),
                event_payload=arguments.get("event_payload"),
                skip_precheck=bool(arguments.get("skip_precheck", False)),
            )
            return {
                "run": outcome["run"],
                "folded": bool(outcome["folded"]),
                "skipped": bool(outcome["skipped"]),
            }

        if action == "runs_list":
            runs = await db_automations.list_runs(
                automation_id=arguments.get("automation_id"),
                status=arguments.get("status"),
                subject_key=arguments.get("subject_key"),
                limit=arguments.get("limit", 50),
            )
            return {"runs": runs}

        if action == "watch_pr":
            result = await watch_pr_automation.register_watch_pr(
                entity_ref=arguments["entity_ref"],
                manager_id=arguments.get("manager_id", "manager"),
                project_id=arguments.get("project_id"),
                name=arguments.get("name"),
                origin_dispatch_id=arguments.get("origin_dispatch_id"),
                task_id=arguments.get("task_id"),
                target_session_key=arguments.get("target_session_key"),
                work_item_id=arguments.get("work_item_id"),
                max_fix_attempts=arguments.get("max_fix_attempts", watch_pr_automation.DEFAULT_MAX_FIX_ATTEMPTS),
                who_can_ask=arguments.get("who_can_ask"),
                owner_gate=arguments.get("owner_gate", True),
                pr_author=arguments.get("pr_author"),
                bot_allowlist=arguments.get("bot_allowlist"),
                precheck_command=arguments.get("precheck_command"),
                precheck_timeout_sec=arguments.get("precheck_timeout_sec", 30),
                precheck_work_dir=arguments.get("precheck_work_dir", ""),
            )
            return {
                "automation": result["automation"],
                "watch": _project_watch(result["watch"]),
                "created": bool(result["created"]),
            }

    except PublicOpError:
        raise
    except Exception as exc:
        _raise_error(exc)

    raise PublicOpError(ErrorCode.INVALID, f"unknown operation: {operation.operation_id}")
