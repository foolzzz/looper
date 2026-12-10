"""Switch-gated operator-only ``/api/v1/browser/*`` operations for Mode A managed browser."""

from __future__ import annotations

from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_OBJ, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, OpError, optional_capabilities

_NULL_INT: dict = {"type": ["integer", "null"]}

ENABLED_BY = optional_capabilities.browser_v1_enabled

_LOGIN_STATE = {"type": "string", "enum": ["never", "logged_in", "login_required"]}
_WRITE_POLICY = {"type": "string", "enum": ["read_only", "confirm_each", "allowlist"]}

BROWSER_SETTINGS = _object(
    {
        "enabled": _BOOL,
        "user_chrome": _BOOL,
        "desktop": _BOOL,
        "retention_days": _INT,
    },
    closed=True,
)
BROWSER_SETTINGS_UPDATE = _object(
    {
        "enabled": {"type": ["boolean", "null"]},
        "user_chrome": {"type": ["boolean", "null"]},
        "desktop": {"type": ["boolean", "null"]},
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


OPERATIONS = (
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
            return await browser_settings.update(arguments)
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
    raise OpError(ErrorCode.NOT_FOUND, f"unknown browser operation: {name}")
