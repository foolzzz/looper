"""Switch-gated operator-only ``/api/v1/browser/*`` operations for Mode A browser and Mode C desktop."""

from __future__ import annotations

import asyncio

from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_OBJ, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, OpError, optional_capabilities

_NULL_INT: dict = {"type": ["integer", "null"]}
_NULL_BOOL: dict = {"type": ["boolean", "null"]}
_NUM: dict = {"type": "number"}

ENABLED_BY = optional_capabilities.browser_v1_enabled

_LOGIN_STATE = {"type": "string", "enum": ["never", "logged_in", "login_required"]}
_WRITE_POLICY = {"type": "string", "enum": ["read_only", "confirm_each", "allowlist"]}

BROWSER_SETTINGS = _object(
    {
        "enabled": _BOOL,
        "user_chrome": _BOOL,
        "desktop": _BOOL,
        "embedded": _BOOL,
        "annotations": _BOOL,
        "desktop_background_v2": _BOOL,
        "retention_days": _INT,
    },
    closed=True,
)
BROWSER_SETTINGS_UPDATE = _object(
    {
        "enabled": {"type": ["boolean", "null"]},
        "user_chrome": {"type": ["boolean", "null"]},
        "desktop": {"type": ["boolean", "null"]},
        "embedded": {"type": ["boolean", "null"]},
        "annotations": {"type": ["boolean", "null"]},
        "desktop_background_v2": {"type": ["boolean", "null"]},
        "retention_days": {"type": ["integer", "null"], "minimum": 1, "maximum": 3650},
    },
    [],
    closed=True,
)
BROWSER_PROFILE = _object(
    {
        "id": _STR,
        "directory": _STR,
        "login_state": _LOGIN_STATE,
        "login_url": _NULL_STR,
        "login_hosts": _array(_STR),
        "allowed_hosts": _array(_STR),
        "write_hosts": _array(_STR),
        "write_policy": _WRITE_POLICY,
        "external_web": _BOOL,
        "logged_in_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)
BROWSER_PROFILE_UPDATE = _object(
    {
        "login_url": _NULL_STR,
        "login_hosts": _array(_STR),
        "allowed_hosts": _array(_STR),
        "write_hosts": _array(_STR),
        "write_policy": _WRITE_POLICY,
        "external_web": _BOOL,
    },
    [],
    closed=True,
)
BROWSER_SESSION = _object(
    {
        "id": _INT,
        "mode": _STR,
        "profile_id": _NULL_STR,
        "initiator": _STR,
        "record_id": _NULL_INT,
        "task_id": _NULL_STR,
        "state": _STR,
        "end_reason": _NULL_STR,
        "actions": _INT,
        "screenshots": _INT,
        "snapshot_chars": _INT,
        "started_at": _NULL_STR,
        "last_action_at": _NULL_STR,
        "ended_at": _NULL_STR,
    },
    closed=True,
)
BROWSER_ACTION = _object(
    {
        "id": _INT,
        "session_id": _INT,
        "seq": _INT,
        "tool": _STR,
        "arguments": _OBJ,
        "url": _NULL_STR,
        "target": _NULL_OBJ,
        "kind": _STR,
        "effect": _STR,
        "purpose": _NULL_STR,
        "level": _STR,
        "decision": _STR,
        "review_id": _NULL_INT,
        "confirmation_id": _NULL_STR,
        "result": _STR,
        "screenshots": _array(_STR),
        "referenced_in": _NULL_STR,
        "duration_ms": _NULL_INT,
        "created_at": _NULL_STR,
    },
    closed=True,
)

SCHEMAS = {
    "BrowserSettings": BROWSER_SETTINGS,
    "BrowserProfile": BROWSER_PROFILE,
    "BrowserSession": BROWSER_SESSION,
    "BrowserAction": BROWSER_ACTION,
}
RESULTS = {}


def _op(
    action: str,
    summary: str,
    description: str,
    request: dict,
    result: dict,
    *,
    risk: str = "read",
    confirms: bool = False,
) -> Operation:
    return Operation(
        f"browser.{action}",
        "POST",
        f"/api/v1/browser/{action}",
        summary,
        description,
        request,
        result,
        risk=risk,
        confirms=confirms,
        operator_only=True,
        level=ActionLevel.INSIDE,
    )


BROWSER_OPERATIONS = (
    _op(
        "settings_get",
        "Read managed browser feature switches and retention settings.",
        "Read managed browser feature switches and audit screenshot retention settings.",
        _object({}, closed=True),
        BROWSER_SETTINGS,
    ),
    _op(
        "settings_update",
        "Update managed browser feature switches or retention days.",
        "Update managed browser feature switches or retention days. Null restores the built-in default.",
        BROWSER_SETTINGS_UPDATE,
        BROWSER_SETTINGS,
        risk="high",
        confirms=True,
    ),
    _op(
        "profile_get",
        "Read the Mode A managed browser profile policy and login state.",
        "Read the Mode A managed browser profile policy, host allowlists, write policy, and login state.",
        _object({}, closed=True),
        BROWSER_PROFILE,
    ),
    _op(
        "profile_update",
        "Update the Mode A managed browser profile policy and host lists.",
        "Update allowed_hosts, write_hosts, write_policy, external_web, login_url, or login_hosts on profile-a.",
        BROWSER_PROFILE_UPDATE,
        BROWSER_PROFILE,
        risk="high",
        confirms=True,
    ),
    _op(
        "sessions_list",
        "List managed browser sessions.",
        "List recent managed browser sessions, optionally filtered by task_id or state.",
        _object(
            {
                "task_id": _NULL_STR,
                "state": {"type": ["string", "null"], "enum": ["open", "closed", None]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object({"sessions": _array(BROWSER_SESSION)}, closed=True),
    ),
    _op(
        "actions_list",
        "List audited browser actions.",
        "List audited browser actions, optionally filtered by session_id or task_id.",
        _object(
            {
                "session_id": _NULL_INT,
                "task_id": _NULL_STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            },
            [],
            closed=True,
        ),
        _object({"actions": _array(BROWSER_ACTION)}, closed=True),
    ),
    _op(
        "login_complete",
        "Mark the Mode A managed browser profile as logged in.",
        "Mark the Mode A managed browser profile as logged_in after the operator finishes interactive sign-in.",
        _object({}, closed=True),
        BROWSER_PROFILE,
        risk="write",
        confirms=False,
    ),
    _op(
        "confirm",
        "Approve or decline a pending bound browser write confirmation.",
        "Operator-only approval or refusal of a pending parameter- and page-state-bound browser write confirmation.",
        _object(
            {
                "confirmation_id": {"type": "string", "minLength": 1},
                "decision": {"type": "string", "enum": ["approve", "decline"]},
                "expected_args_digest": _NULL_STR,
            },
            ["confirmation_id", "decision"],
            closed=True,
        ),
        _object(
            {
                "ok": _BOOL,
                "code": _NULL_STR,
                "message": _NULL_STR,
                "action_id": _NULL_INT,
                "tab": _NULL_STR,
                "url": _NULL_STR,
                "title": _NULL_STR,
                "effect": _NULL_STR,
                "screenshots": _array(_STR),
            },
            ["ok"],
            closed=False,
        ),
        risk="write",
        confirms=False,
    ),
    _op(
        "confirmations_list",
        "List pending operator confirmations for managed browser writes.",
        "List pending redacted parameter- and page-state-bound confirmations awaiting operator decision.",
        _object({}, closed=True),
        _object({"confirmations": _array(_OBJ)}, closed=True),
    ),
    _op(
        "project_get",
        "Read a project's managed browser access flag.",
        "Read whether managed browser access is enabled for operator-initiated tasks in a project.",
        _object({"project_id": {"type": "string", "minLength": 1}}, ["project_id"], closed=True),
        _object({"project_id": _STR, "browser": _BOOL}, closed=True),
    ),
    _op(
        "project_update",
        "Enable or disable managed browser access for a project.",
        "Toggle projects.browser for operator-initiated tasks in the named project (requires confirmation).",
        _object(
            {
                "project_id": {"type": "string", "minLength": 1},
                "browser": _BOOL,
            },
            ["project_id", "browser"],
            closed=True,
        ),
        _object({"project_id": _STR, "browser": _BOOL}, closed=True),
        risk="high",
        confirms=True,
    ),
)

DESKTOP_OPERATIONS = (
    _op(
        "desktop_pending_list",
        "List pending Mode C desktop grant requests and action confirmations.",
        "List pending Mode C desktop grant requests and redacted bound action confirmations across active sessions.",
        _object({}, closed=True),
        _object(
            {
                "grants": _array(
                    _object(
                        {
                            "grant_request_id": _STR,
                            "bundle_id": _STR,
                            "scope": _STR,
                            "owner_key": _STR,
                            "expires_at": _NUM,
                        },
                        closed=True,
                    )
                ),
                "confirmations": _array(
                    _object(
                        {
                            "confirmation_id": _STR,
                            "binding_hash": _STR,
                            "effect": _STR,
                            "bundle_id": _STR,
                            "ref": _NULL_STR,
                            "role": _NULL_STR,
                            "is_secure": _BOOL,
                            "requires_foreground": _BOOL,
                            "model_stated_purpose": _NULL_STR,
                            "bound_arguments": _OBJ,
                            "owner_key": _STR,
                            "expires_at": _NUM,
                        },
                        closed=True,
                    )
                ),
            },
            closed=True,
        ),
    ),
    _op(
        "desktop_grant_decide",
        "Approve or reject a pending Mode C desktop app grant request.",
        "Approve or reject a pending Mode C desktop app grant request outside the model loop.",
        _object(
            {
                "grant_request_id": {"type": "string", "minLength": 1},
                "decision": {"type": "string", "enum": ["approve", "reject"]},
            },
            ["grant_request_id", "decision"],
            closed=True,
        ),
        _object(
            {
                "status": _STR,
                "grant_request_id": _NULL_STR,
                "code": _NULL_STR,
                "message": _NULL_STR,
                "approved_by_operator": _NULL_BOOL,
                "active_indicator": _NULL_STR,
                "bundle_id": _NULL_STR,
                "scope": _NULL_STR,
                "turn_id": _NULL_STR,
            },
            ["status"],
            closed=False,
        ),
        risk="write",
        confirms=False,
    ),
    _op(
        "desktop_confirm",
        "Approve or reject a pending Mode C desktop action confirmation.",
        "Approve or reject a pending parameter- and observation-bound Mode C desktop action confirmation.",
        _object(
            {
                "confirmation_id": {"type": "string", "minLength": 1},
                "decision": {"type": "string", "enum": ["approve", "reject"]},
                "expected_binding_hash": _NULL_STR,
            },
            ["confirmation_id", "decision"],
            closed=True,
        ),
        _object(
            {
                "status": _STR,
                "confirmation_id": _NULL_STR,
                "code": _NULL_STR,
                "message": _NULL_STR,
                "confirmed": _NULL_BOOL,
                "approved_by_operator": _NULL_BOOL,
                "active_indicator": _NULL_STR,
            },
            ["status"],
            closed=False,
        ),
        risk="write",
        confirms=False,
    ),
    _op(
        "desktop_doctor",
        "Run the 7-point non-intrusive Mode C desktop diagnostic check.",
        "Run the 7-point non-intrusive diagnostic check for the local com.looper.desktop Mode C service.",
        _object({}, closed=True),
        _object(
            {
                "ok": _BOOL,
                "label": _STR,
                "platform": _STR,
                "checks": _array(
                    _object(
                        {
                            "id": _STR,
                            "status": _STR,
                            "ok": _BOOL,
                            "detail": _STR,
                            "remediation": _NULL_STR,
                            "latency_ms": {"type": ["number", "null"]},
                            "state": _NULL_STR,
                            "holder_session_id": _NULL_STR,
                            "trusted": _NULL_BOOL,
                            "identifier": _NULL_STR,
                            "authority": _NULL_STR,
                            "running": _NULL_BOOL,
                            "pid": _NULL_INT,
                        },
                        ["id", "status", "ok", "detail"],
                        closed=False,
                    )
                ),
                "remediation": _array(_STR),
            },
            ["ok", "label", "platform", "checks", "remediation"],
            closed=True,
        ),
        risk="read",
        confirms=False,
    ),
)

OPERATIONS = (*BROWSER_OPERATIONS, *DESKTOP_OPERATIONS)


def active_operations() -> tuple[Operation, ...]:
    """Return active browser operations; Mode C desktop approval endpoints appear only when ``browser.desktop`` is on."""
    if not optional_capabilities.browser_v1_enabled():
        return ()
    if optional_capabilities.desktop_v1_enabled():
        return OPERATIONS
    return BROWSER_OPERATIONS


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id == "browser.settings_update":
        if not arguments:
            raise OpError(ErrorCode.INVALID, "give at least one browser setting to update")
        if arguments.get("user_chrome") is True:
            raise OpError(ErrorCode.INVALID, "user_chrome (Mode B) is not implemented yet")
        parts = ", ".join(f"{k}={v!r}" for k, v in sorted(arguments.items()))
        return f"Update managed browser settings ({parts})?"
    if operation.operation_id == "browser.profile_update":
        if not arguments:
            raise OpError(ErrorCode.INVALID, "give at least one profile field to update")
        parts = ", ".join(f"{k}={v!r}" for k, v in sorted(arguments.items()))
        return f"Update managed browser profile-a policy ({parts})?"
    if operation.operation_id == "browser.project_update":
        from ...db import projects as db_projects

        project_id = str(arguments["project_id"])
        project = await db_projects.get_project(project_id)
        if project is None:
            raise OpError(ErrorCode.NOT_FOUND, f"project {project_id!r} not found")
        state = "Enable" if arguments["browser"] else "Disable"
        return f"{state} managed browser access for project {project['name']!r} ({project_id})?"
    return None


def _sanitize_desktop_doctor_report(raw: dict) -> dict:
    """Return a path-redacted 7-point doctor report safe for Web/API clients."""
    allowed_fields = (
        "id",
        "status",
        "ok",
        "detail",
        "remediation",
        "latency_ms",
        "state",
        "holder_session_id",
        "trusted",
        "identifier",
        "authority",
        "running",
        "pid",
    )
    sanitized_checks: list[dict] = []
    for item in raw.get("checks") or ():
        if not isinstance(item, dict):
            continue
        entry: dict = {}
        for key in allowed_fields:
            if key in item:
                entry[key] = item[key]
        detail = str(entry.get("detail") or "")
        raw_path = item.get("path")
        if isinstance(raw_path, str) and raw_path and raw_path in detail:
            detail = detail.replace(raw_path, "<local-path>")
        entry["id"] = str(entry.get("id") or "unknown")
        entry["status"] = str(entry.get("status") or "fail")
        entry["ok"] = bool(entry.get("ok"))
        entry["detail"] = detail
        sanitized_checks.append(entry)
    return {
        "ok": bool(raw.get("ok")),
        "label": str(raw.get("label") or "com.looper.desktop"),
        "platform": str(raw.get("platform") or ""),
        "checks": sanitized_checks,
        "remediation": [str(item) for item in (raw.get("remediation") or ()) if isinstance(item, str)],
    }


async def run(server, operation, arguments, principal, headers):
    from ...db import projects as db_projects
    from ..browser import audit, browser_settings

    name = operation.operation_id
    if name == "browser.settings_get":
        return browser_settings.view()
    if name == "browser.settings_update":
        if arguments.get("user_chrome") is True:
            raise OpError(ErrorCode.INVALID, "user_chrome (Mode B) is not implemented yet")
        try:
            return await optional_capabilities.browser_settings_update(arguments)
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    if name == "browser.profile_get":
        return await audit.ensure_profile()
    if name == "browser.profile_update":
        try:
            return await audit.update_browser_profile(arguments)
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    if name == "browser.sessions_list":
        sessions = await audit.list_sessions(
            task_id=arguments.get("task_id"),
            state=arguments.get("state"),
            limit=arguments.get("limit", 50),
        )
        return {"sessions": sessions}
    if name == "browser.actions_list":
        actions = await audit.list_actions(
            session_id=arguments.get("session_id"),
            task_id=arguments.get("task_id"),
            limit=arguments.get("limit", 100),
        )
        return {"actions": actions}
    if name == "browser.login_complete":
        return await audit.set_login_state("logged_in")
    if name == "browser.confirm":
        runtime_root = getattr(server, "_runtime_root", None)
        return await optional_capabilities.operator_confirm_browser(
            str(arguments["confirmation_id"]),
            str(arguments["decision"]),
            expected_args_digest=arguments.get("expected_args_digest"),
            runtime_root=runtime_root,
        )
    if name == "browser.confirmations_list":
        runtime_root = getattr(server, "_runtime_root", None)
        return {"confirmations": optional_capabilities.list_pending_browser_confirmations(runtime_root=runtime_root)}
    if name == "browser.project_get":
        project_id = str(arguments["project_id"])
        project = await db_projects.get_project(project_id)
        if project is None:
            raise OpError(ErrorCode.NOT_FOUND, f"project {project_id!r} not found")
        return {"project_id": project_id, "browser": bool(project.get("browser", False))}
    if name == "browser.project_update":
        project_id = str(arguments["project_id"])
        enabled = bool(arguments["browser"])
        ok = await db_projects.set_browser(project_id, enabled)
        if not ok:
            raise OpError(ErrorCode.NOT_FOUND, f"project {project_id!r} not found")
        return {"project_id": project_id, "browser": enabled}
    if name in ("browser.desktop_pending_list", "browser.desktop_grant_decide", "browser.desktop_confirm", "browser.desktop_doctor"):
        if not optional_capabilities.desktop_v1_enabled():
            raise OpError(ErrorCode.FORBIDDEN, "Desktop automation capability is disabled.")
        if name == "browser.desktop_doctor":
            from ..browser.desktop.doctor import run_doctor

            raw = await asyncio.to_thread(run_doctor)
            return _sanitize_desktop_doctor_report(raw)
        runtime_root = getattr(server, "_runtime_root", None)
        if name == "browser.desktop_pending_list":
            return await optional_capabilities.list_pending_desktop(runtime_root=runtime_root)
        if name == "browser.desktop_grant_decide":
            return await optional_capabilities.operator_decide_desktop_grant(
                str(arguments["grant_request_id"]),
                str(arguments["decision"]),
                runtime_root=runtime_root,
            )
        return await optional_capabilities.operator_confirm_desktop(
            str(arguments["confirmation_id"]),
            str(arguments["decision"]),
            expected_binding_hash=arguments.get("expected_binding_hash"),
            runtime_root=runtime_root,
        )
    raise OpError(ErrorCode.NOT_FOUND, f"unknown browser operation: {name}")
