"""``/api/v1``: the one API local agents and scripts use (RFC ``looper-client-skill`` §5.2).

This module holds what every answer shares: who is calling (``Principal``), the typed errors and their HTTP status,
and ``whoami``; and the operations: the ops tools of an API client, one operation per tool action, and the few
declared by hand, with the OpenAPI document generated from them (RFC §5.1–§5.3).
"""

from __future__ import annotations

import copy
import functools
import math
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import looper
from .action_levels import ActionLevel

from .ops import (SELF, TOOL_CLIENT_CONFIRM, ClientConfirm, ClientConfirmRule, ErrorCode, ErrorDetails, OpError,
                  Tool, optional_capabilities)

API_VERSION = 1

CHAT_STREAM_SECONDS = 1800  # how long a chat.send stream waits for the Manager's answer
CONVERSATION_PREFIX = "cli-"  # the id of a conversation an API client opened

OK = "200 OK"
ACCEPTED = "202 Accepted"

STATUS: dict[ErrorCode, str] = {
    ErrorCode.INTERNAL: "500 Internal Server Error",
    ErrorCode.INVALID: "400 Bad Request",
    ErrorCode.INVALID_PATH: "400 Bad Request",
    ErrorCode.INVALID_CURSOR: "400 Bad Request",
    ErrorCode.CURSOR_SESSION_MISMATCH: "400 Bad Request",
    ErrorCode.UNAUTHORIZED: "401 Unauthorized",
    ErrorCode.FORBIDDEN: "403 Forbidden",
    ErrorCode.BLOCKED: "403 Forbidden",
    ErrorCode.NOT_FOUND: "404 Not Found",
    ErrorCode.CONFLICT: "409 Conflict",
    ErrorCode.FINGERPRINT_DRIFTED: "409 Conflict",
    ErrorCode.TASK_ACTIVE: "400 Bad Request",
    ErrorCode.TASK_RUN_CHANGED: "409 Conflict",
    ErrorCode.REQUIREMENT_CHANGED: "409 Conflict",
    ErrorCode.TASK_MANAGER_OFF: "409 Conflict",
    ErrorCode.MID_TURN_INPUT_OFF: "409 Conflict",
    ErrorCode.TASK_MANAGER_BUSY: "409 Conflict",
    ErrorCode.TASK_MANAGER_RUNTIME_UNSUPPORTED: "400 Bad Request",
    ErrorCode.NETWORK_POLICY_INVALID: "400 Bad Request",
    ErrorCode.EXPIRED: "410 Gone",
    ErrorCode.RATE_LIMITED: "429 Too Many Requests",
    ErrorCode.UNAVAILABLE: "503 Service Unavailable",
}
_DEFAULT_STATUS = "400 Bad Request"


@dataclass(frozen=True)
class Principal:
    """Who calls: the operator (their token, session, or paired mobile device), or an API client (``lpc_`` token)."""

    kind: Literal["client", "operator"]
    client_id: str | None = None
    client_name: str | None = None
    device_id: str | None = None
    device_scope: Literal["full", "read_only"] | None = None

    @property
    def key(self) -> str:
        if self.device_id:
            return f"device:{self.device_id}"
        return f"client:{self.client_id}" if self.kind == "client" else "operator"


OPERATOR = Principal("operator")


def error(code: ErrorCode, message: str, *, details: ErrorDetails | None = None,
          field: str | None = None, status: str | None = None) -> tuple[str, dict[str, Any]]:
    return status or STATUS.get(code, _DEFAULT_STATUS), {"status": "error", "error": {"code": code.value, "message": message,
        **({"field": field} if field is not None else {}),
        **({"details": details} if details is not None else {})}}


def answer_status(answer: Mapping[str, Any]) -> str:
    """The HTTP status of an operation's answer (``ok``, ``needs_confirmation`` or ``error``)."""
    status = answer.get("status")
    if status == "ok":
        return OK
    if status in ("needs_confirmation", "pending_operator"):
        return ACCEPTED
    return STATUS.get(ErrorCode(answer["error"]["code"]), _DEFAULT_STATUS)


def whoami(principal: Principal) -> dict[str, Any]:
    client = ({"id": principal.client_id, "name": principal.client_name} if principal.kind == "client" else None)
    return {"status": "ok", "result": {
        "principal": principal.kind, "client": client, "looper_version": looper.__version__,
        "api_version": API_VERSION}}


# --- the operations ---

PREFIX = "/api/v1"
SESSION_PATTERN = "^[A-Za-z0-9._:-]{1,64}$"
_CONFIRMATION_NOTE = " Some calls answer needs_confirmation first; POST /api/v1/confirm runs them."


@dataclass(frozen=True)
class Operation:
    operation_id: str  # "tasks.list", "task_create", "chat.send"
    method: str  # "POST" or "GET"
    path: str  # "/api/v1/ops/tasks/list"
    summary: str  # the description's first sentence, at most 120 characters
    description: str
    request: Mapping[str, Any] | None  # JSON Schema of the body; None for GET
    result: Mapping[str, Any]  # JSON Schema of OpOk.result
    tool: str | None = None
    action: str | None = None
    risk: str | None = None  # "read" | "write" | "high"
    hand: bool = False  # loopercli has a hand-written command for it (x-looper-cli-hand)
    stream: bool = False  # answers text/event-stream
    confirms: bool = False  # a call may answer needs_confirmation (a write, or a tool that escalates)
    operator_only: bool = False  # credential management never accepts an API client
    credential_write: bool = False  # bypass argument/result audit and redact failures
    stream_description: str | None = None
    stream_events: Mapping[str, Any] | None = None
    audit_operator: bool = True  # dashboard operations may opt out of the Manager/client action trail
    cli: bool = True  # False: dashboard/DM only; never generate a loopercli command
    # Where a call reaches (the outbound-review RFC, section 4): ``level``, or ``level_of`` its arguments when they
    # decide it. Not in the OpenAPI document.
    level: ActionLevel = ActionLevel.INSIDE
    level_of: Callable[[Mapping[str, Any]], Awaitable[ActionLevel]] | None = None
    # Who confirms a client's call (``ops.ClientConfirmRule``): by default the client itself; ``OPERATOR(...)`` stores
    # the call as a request that only the operator confirms (``agents/client_requests.py``).
    client_confirm: ClientConfirmRule = SELF


def _summary(description: str) -> str:
    first = description.split(". ", 1)[0].strip()
    return first if len(first) <= 120 else first[:119].rstrip() + "…"


_STR: dict[str, Any] = {"type": "string"}
_NULL_STR: dict[str, Any] = {"type": ["string", "null"]}
_INT: dict[str, Any] = {"type": "integer"}
_BOOL: dict[str, Any] = {"type": "boolean"}
_OBJ: dict[str, Any] = {"type": "object"}
_NULL_OBJ: dict[str, Any] = {"type": ["object", "null"]}


def _array(items: Mapping[str, Any] = _OBJ) -> dict[str, Any]:
    return {"type": "array", "items": dict(items)}


def _object(properties: Mapping[str, Any], required: Sequence[str] | None = None, *,
            closed: bool = False) -> dict[str, Any]:
    """An object schema: ``required`` defaults to every property; extra keys are allowed unless ``closed``."""
    schema: dict[str, Any] = {"type": "object", "properties": dict(properties),
                              "additionalProperties": not closed}
    names = list(properties) if required is None else list(required)
    if names:
        schema["required"] = names
    return schema


_LISTED = {"task_id": _STR, "name": _STR, "status": _STR, "group": _STR, "project": _NULL_STR,
           "created_at": _NULL_STR}
_TASK_ID_ONLY = {"task_id": _STR}
_GATE_ANSWER = {"task_id": _STR, "gate": _OBJ, "message": _OBJ, "delivered": _STR}
_PLAN = _object({
    "applied": _BOOL, "counts": {"type": "object", "additionalProperties":
        _object(dict.fromkeys(("added", "changed", "unchanged", "skipped"), _INT), closed=True)},
    "changes": _array(_object({"section": _STR, "key": _STR, "action": {"type": "string", "enum": ["added", "changed", "skipped"]},
                               "fields": _array(_STR), "reason": _STR, "code": _STR, "reasons": _array(_STR)},
                              ["section", "key", "action"])),
    "need_secret": _array(_object({"section": _STR, "key": _STR, "names": _array(_STR),
                                   "target": _object({"kind": {"type": "string", "enum": ["provider", "mcp", "channel"]}, "id": _STR})},
                                  ["section", "key", "names"])),
    "notes": _array(_STR)})

# Configuration DTOs are deliberately separate from the model-visible tool schemas.
TEMPLATE_CONFIG = _object({
    "key": {"type": "string", "pattern": r"^[a-z][a-z0-9_-]{0,31}$"}, "name": _STR,
    "description": _STR, "requirement": _STR, "planner_instructions": _STR, "project": _NULL_STR,
    "workspace_mode": {"type": ["string", "null"], "enum": ["worktree", "in_place", None]},
    "profiles": _object(dict.fromkeys(("planner", "worker", "reviewer"), _STR), [], closed=True),
    "role_templates": _array(_STR), "repoint": _BOOL,
    "inputs": _array(_object({"key": _STR, "label": _STR,
        "kind": {"type": "string", "enum": ["text", "url"]}, "required": _BOOL,
        "pattern": _STR, "hint": _STR}, ["key", "label"], closed=True)),
}, ["key", "name"], closed=True)
_MANAGER_INSTALLS = _array(_object({
    "item": _object({"kind": {"type": "string", "enum": ["plugin", "skill"]},
                     "name": {"type": "string", "minLength": 1}}, ["kind", "name"], closed=True),
    "enabled": _BOOL,
}, ["item", "enabled"], closed=True))
_MANAGER_CONFIG_FIELDS = {
    "id": {"type": "string", "pattern": r"^manager(?:-[a-z][a-z0-9-]{1,30})?$"}, "name": _STR,
    "description": _STR,
    "system_prompt": {"type": "string", "pattern": r"\S", "maxLength": 20_000},
    "profile": _NULL_STR, "tools": {"type": "string", "enum": ["all", "tasks"]},
    "task_scope": {"type": "string", "enum": ["all", "own", "projects"]},
    "scope_projects": _array(_STR),
    "task_policy": {"type": "string", "enum": ["free", "templates_only"]},
    "idle_timeout_seconds": {"type": "integer", "anyOf": [{"const": 0}, {"minimum": 60, "maximum": 86400}]},
    "enabled": _BOOL, "templates": _array(TEMPLATE_CONFIG), "installs": _MANAGER_INSTALLS,
}


def _manager_config(template: dict[str, Any]) -> dict[str, Any]:
    fields = {**_MANAGER_CONFIG_FIELDS, "templates": _array(template)}
    return {**_object(fields, ["id", "name"], closed=True), "oneOf": [
        _object({"id": {"const": "manager"}, "name": _STR, "description": _STR,
                 "idle_timeout_seconds": {"type": "integer", "const": 0},
                 "installs": _MANAGER_INSTALLS}, ["id", "name"], closed=True),
        _object({**fields, "id": {"type": "string", "pattern": r"^manager-[a-z][a-z0-9-]{1,30}$"}},
                ["id", "name"], closed=True),
    ]}


MANAGER_CONFIG = _manager_config(TEMPLATE_CONFIG)
BOT_CONFIG = {**_object({
    "channel_id": _STR,
    "channel_type": {"type": "string", "enum": ["telegram", "lark", "lark_bot"]},
    "manager_id": _STR, "display_name": _NULL_STR, "enabled": _BOOL, "config": _OBJ,
}, ["channel_id", "channel_type", "config"], closed=True), "anyOf": [
    {"required": ["manager_id"]},
    {"properties": {"channel_id": {"enum": ["channel-telegram", "channel-lark", "channel-lark_bot"]}}},
]}
_CONFIG_PROPERTIES = {
    "format": _STR, "looper_version": _STR, "exported_at": _STR, "secrets": _STR,
    "runtimes": _array(), "providers": _array(), "models": _array(), "profiles": _array(),
    "settings": _OBJ, "channels": _array(), "catalog": _array(), "installs": _array(), "projects": _array(),
    "workflows": _array(),
    "gateway": _object({"aliases": _array(_object({"alias": _STR,
        "model": _object({"provider": _STR, "name": _STR, "protocol": {"const": "openai-chat", "type": "string"}}, closed=True)},
        closed=True))}, [], closed=True),
}
_CONFIG_MODES = _object({
    "active": _NULL_STR,
    "custom": _array(_object({
        "name": _STR, "assignments": {"type": "object", "additionalProperties": _NULL_STR},
    }, ["name", "assignments"], closed=True)),
}, closed=True)
CONFIG_DOCUMENT = _object({**_CONFIG_PROPERTIES, "format": {**_STR, "const": "looper-config/v5"},
                           "modes": _CONFIG_MODES,
                           "managers": _array(MANAGER_CONFIG), "channels": _array(BOT_CONFIG)},
                          ["format"], closed=True)
# Imports may overlay an existing template; exports still require its complete identity.
_IMPORT_MANAGERS = _array(_manager_config({**TEMPLATE_CONFIG, "required": ["key"]}))
CONFIG_IMPORT_DOCUMENT = {
    **CONFIG_DOCUMENT, "properties": {**CONFIG_DOCUMENT["properties"], "managers": _IMPORT_MANAGERS,
                                     "format": {**_STR, "enum": ["looper-config/v4", "looper-config/v5"]}},
}

RESULTS: dict[str, dict[str, Any]] = {
    "auth.set_password": _object({"user": _STR, "password_set": _BOOL}),
    "auth.clear_password": _object({"removed": _BOOL}),
    "auth.sign_out_everywhere": _object({"signed_out": _BOOL}),
    "system.check": _object({"checks": _array(_object({
        "id": _STR, "label": _STR, "status": {"type": "string", "enum": ["ok", "warn", "fail", "skip"]},
        "detail": _STR, "fix": _STR}))}),
    "config.export": _object({"document": CONFIG_DOCUMENT}),
    "config.import_preview": _object({"import_id": _STR, "bytes": _INT, "file": _OBJ,
                                      "expires_at": _STR, "plan": _PLAN}),
    "config.import_apply": _object({"import_id": _STR, "plan": _PLAN}),
    "config.import_cancel": _object({"deleted": _STR}),
    "config_export": _object({"path": _STR, "format": _STR, "bytes": _INT, "counts": _OBJ,
                               "secrets_left_out": _INT, "path_documents_to_repoint": _INT, "note": _STR}),
    "tasks.list": _object({"tasks": _array(_object(_LISTED)), "more": _BOOL}),
    "tasks.get": _object({
        **_LISTED, "phase": _NULL_STR, "work_dir": _NULL_STR, "requirement": _NULL_STR, "steps": _array(),
        "workflow": {"type": ["object", "null"]},
        "waits": _array(), "roles": _array(), "supplements": _array(), "latest_progress": _NULL_STR,
        "result": _NULL_STR, "cost_usd": {"type": ["number", "null"]}, "concurrency": _OBJ, "gates": _array(),
        "cost_by_role": _object({role: _object({"cost_usd": {"type": "number"}, "runs": _INT})
                                 for role in ("planner", "worker", "reviewer", "explorer")}),
    }, [*_LISTED, "phase", "work_dir", "requirement", "steps", "waits", "supplements", "latest_progress", "result",
        "cost_usd", "concurrency"]),
    "task_pipeline": _object({
        **_TASK_ID_ONLY, "name": _STR, "status": _STR, "group": _STR, "phase": _NULL_STR, "steps": _array(),
        "gates": _array(), "waits": _array()}),
    "task_create": _object({
        **_TASK_ID_ONLY, "name": _STR, "status": _STR, "project": _STR, "project_created": _BOOL, "work_dir": _STR,
        "workspace_mode": _STR, "manager_id": _STR},
        ["task_id", "name", "status", "project", "project_created", "work_dir", "workspace_mode"]),
    "task_instruct": _object({**_TASK_ID_ONLY, "supplement_id": {"type": ["integer", "string"]}, "note": _STR}),
    "gates.list": _object({"gates": _array(), "total": _INT, "counts": _OBJ, "limit": _INT, "offset": _INT}),
    "gates.messages": _object({**_TASK_ID_ONLY, "gate": _OBJ, "messages": _array()}),
    "gates.reply": _object(_GATE_ANSWER),
    "gates.end": _object(_GATE_ANSWER),
    "overview": _object({
        "tasks": _OBJ, "running_tasks": _array(), "step_runs": _array(), "projects": _array(),
        "waiting_gates": _INT, "spend_today": _OBJ, "unhealthy": _array()}),
    # The hand operations (the chat ones are card 5's to serve).
    "chat.send": {"type": "string"},
    "chat.messages": _object({
        "conversation_id": _STR, "manager_id": _STR,
        "messages": _array(_object({"message_id": _STR, "role": _STR, "content": _STR, "created_at": _STR})),
        "next_cursor": _NULL_STR, "has_more": _BOOL}),
    "chat.conversations": _object({"conversations": _array(_object({
        "conversation_id": _STR, "manager_id": _STR, "created_at": _STR, "last_message_at": _NULL_STR,
        "last_content": _NULL_STR}))}),
    "openapi": _object({"openapi": {"const": "3.1.0"}, "info": _object({
        "title": _STR, "version": _STR, "description": _STR}), "servers": _array(_object({"url": _STR})),
        "security": _array(), "paths": _OBJ, "components": _OBJ}),
    "whoami": _object({
        "principal": {"type": "string", "enum": ["client", "operator"]},
        "client": _object({"id": _STR, "name": _STR}) | {"type": ["object", "null"]},
        "looper_version": _STR, "api_version": _INT}),
}


# Tools whose v1 operation only the operator may call: a client token can not make the server write an export of the
# configuration (the file carries the personas' private fields), with or without secrets.
OPERATOR_ONLY_TOOLS = frozenset({"looper_config_export"})


def tool_operations(tools: Sequence[Tool]) -> list[Operation]:
    """One operation per action of a tool that has an ``action``, otherwise one per tool."""
    results = dict(RESULTS)
    for domain in domains():
        for name, schema in domain.RESULTS.items():
            if name in results:
                raise ValueError(f"duplicate result schema: {name}")
            results[name] = schema
    operations: list[Operation] = []
    for tool in tools:
        base = tool.name.removeprefix("looper_")
        description = tool.description + (_CONFIRMATION_NOTE if tool.escalate is not None else "")
        actions = (tool.schema["properties"]["action"].get("enum")
                   if "action" in (tool.schema.get("required") or ()) else None)
        if not actions:
            operations.append(Operation(
                operation_id=base, method="POST", path=f"{PREFIX}/ops/{base}", summary=_summary(description),
                description=description, request=copy.deepcopy(dict(tool.schema)),
                result=results[base], tool=tool.name, risk=tool.risk.value,
                confirms=tool.risk.value != "read" or tool.escalate is not None,
                client_confirm=TOOL_CLIENT_CONFIRM.get(tool.name, SELF),
                operator_only=tool.name in OPERATOR_ONLY_TOOLS))
            continue
        for action in actions:
            request = copy.deepcopy(dict(tool.schema))
            request["properties"].pop("action", None)
            required = [name for name in request.get("required") or () if name != "action"]
            if required:
                request["required"] = required
            else:
                request.pop("required", None)
            risk = "read" if action in tool.read_actions else tool.risk.value
            operation_id = f"{base}.{action}"
            if operation_id == "task_control.stop":
                request["properties"]["expected_run_no"] = {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional active run number to stop; refuses with 409 task_run_changed if a newer run is active.",
                }
            tool_rule = TOOL_CLIENT_CONFIRM.get(tool.name, SELF)
            action_rule = (tool_rule if risk != "read" and (not tool_rule.actions or action in tool_rule.actions)
                           else SELF)
            operations.append(Operation(
                operation_id=operation_id, method="POST", path=f"{PREFIX}/ops/{base}/{action}",
                summary=_summary(description), description=description, request=request,
                result=results[operation_id], tool=tool.name, action=action, risk=risk,
                confirms=risk != "read" or tool.escalate is not None,
                client_confirm=action_rule,
                operator_only=tool.name in OPERATOR_ONLY_TOOLS))
    return operations


def _hand(operation_id: str, method: str, path: str, description: str, request: Mapping[str, Any] | None, *,
          stream: bool = False, hand: bool = True, operator_only: bool = False) -> Operation:
    return Operation(operation_id=operation_id, method=method, path=f"{PREFIX}{path}",
                     summary=_summary(description), description=description, request=request,
                     result=RESULTS[operation_id], hand=hand, stream=stream, operator_only=operator_only)


HAND_OPERATIONS: tuple[Operation, ...] = (
    _hand("chat.send", "POST", "/chat/send",
          "Say something to the Manager and read its answer as it comes. The answer is a stream of server-sent "
          "events; the conversation is the client's own.",
          {"type": "object", "additionalProperties": False, "required": ["text"], "properties": {
              "text": {"type": "string", "minLength": 1, "maxLength": 32_000},
              "conversation_id": _STR, "manager_id": _STR, "language": {"type": "string", "enum": ["zh", "en"]}}},
          stream=True),
    _hand("chat.messages", "POST", "/chat/messages",
          "Read a conversation of this client after a cursor, oldest first.",
          {"type": "object", "additionalProperties": False, "required": ["conversation_id"], "properties": {
              "conversation_id": _STR, "after": {"type": "string", "minLength": 1},
              "limit": {"type": "integer", "minimum": 1, "maximum": 200}}}),
    _hand("chat.conversations", "POST", "/chat/conversations",
          "List this client's conversations, the most recently active first.",
          {"type": "object", "additionalProperties": False, "properties": {}}),
    _hand("openapi", "GET", "/openapi.json", "This document.", None),
)
WHOAMI = _hand("whoami", "GET", "/whoami", "Who the token calls as, and the Looper version.", None, hand=False)

ONLINE_OPERATIONS: tuple[Operation, ...] = (
    _hand("auth.set_password", "POST", "/auth/set_password",
          "Set the operator password and end every browser session. Operator identity only.",
          _object({"user": {"type": "string", "pattern": "^[A-Za-z0-9._-]{1,64}$"},
                   "password": {"type": "string", "minLength": 8, "writeOnly": True}}, ["password"], closed=True),
          hand=False, operator_only=True),
    _hand("auth.clear_password", "POST", "/auth/clear_password",
          "Clear the operator password and end every browser session. Operator identity only.",
          _object({}, closed=True), hand=False, operator_only=True),
    _hand("auth.sign_out_everywhere", "POST", "/auth/sign_out_everywhere",
          "End every browser session and unused sign-in link. Operator identity only.",
          _object({}, closed=True), hand=False, operator_only=True),
    _hand("system.check", "POST", "/system/check", "Run the doctor's self checks, including pg_dump.",
          _object({}, closed=True), hand=False, operator_only=True),
    _hand("config.export", "POST", "/config/export", "Export the configuration as a portable document.",
          _object({"include_projects": _BOOL, "include_secrets": _BOOL}, [], closed=True), hand=False,
          operator_only=True),
    _hand("config.import_preview", "POST", "/config/import_preview",
          "Stage a configuration document and preview its import without writing configuration.",
          _object({"document": _OBJ}, closed=True), hand=False, operator_only=True),
    Operation("config.import_apply", "POST", f"{PREFIX}/config/import_apply", "Apply a staged configuration import.",
              "Apply a staged configuration import. Operator identity only; the call is confirmed in the same session.",
              _object({"import_id": {"type": "string", "minLength": 1}}, closed=True),
              RESULTS["config.import_apply"], risk="high", confirms=True, operator_only=True),
)


def operations(tools: Sequence[Tool] | None = None) -> list[Operation]:
    if tools is None:
        from .ops.clients import CLIENT_TOOLS

        tools = CLIENT_TOOLS
    registered = [*tool_operations(tools), *HAND_OPERATIONS, WHOAMI, *ONLINE_OPERATIONS]
    registered.extend(op for domain in _active_domains() for op in _domain_operations(domain))
    description = "The calling client confirms its own pending request in this session; not an operator approval."
    registered.append(Operation("confirm", "POST", f"{PREFIX}/confirm", description, description,
        _object({"confirmation_id": {"type": "string", "minLength": 1}}, closed=True),
        {"description": "The result of the confirmed operation; compatible result shapes may overlap.",
         "anyOf": [dict(op.result) for op in registered if op.confirms]}, hand=True))
    ids, paths = set(), set()
    for op in registered:
        if op.operation_id in ids or (op.method, op.path) in paths:
            raise ValueError(f"duplicate operation id or route: {op.operation_id}")
        ids.add(op.operation_id)
        paths.add((op.method, op.path))
        if (op.result.get("x-looper-result-typed") is False or not (
                any(op.result.get(key) for key in ("properties", "$ref", "oneOf", "anyOf"))
                or (op.stream and op.result == {"type": "string"}))):
            raise ValueError(f"missing concrete result schema: {op.operation_id}")
        domain = domain_for(op)
        if domain is not None and op.stream and op.risk not in (None, "read"):
            raise ValueError(f"domain streams must be read-only: {op.operation_id}")
        if domain is not None and op.risk == "high" and not callable(getattr(domain, "impact", None)):
            raise ValueError(f"high operation needs impact: {op.operation_id}")
        if op.credential_write and not op.operator_only:
            raise ValueError(f"credential operation must be operator only: {op.operation_id}")
    return registered


@functools.cache
def domains() -> tuple[Any, ...]:
    """Load discovered domains after Operation and schema helpers exist."""
    from .v1_domains import _DOMAINS

    return _DOMAINS


def _active_domains() -> tuple[Any, ...]:
    """Domains currently active for the OpenAPI document and request routing."""
    return tuple(domain for domain in domains()
                 if getattr(domain, "ENABLED_BY", None) is None or domain.ENABLED_BY())


def _domain_operations(domain: Any) -> Sequence[Operation]:
    """Return currently active operations for ``domain`` (supports per-switch sub-gating)."""
    active = getattr(domain, "active_operations", None)
    if callable(active):
        return active()
    return domain.OPERATIONS


def preload_domains() -> None:
    """Import every discovered domain module before the event loop starts.

    The first import loads the whole domain package (over a hundred modules, some pulling in heavy
    dependencies); the synchronous serve entrypoint calls this while no loop runs, so that cost is
    never charged to the loop as a block during the http startup step. Later calls hit the cache.
    """
    domains()


def domain_for(operation: Operation) -> Any | None:
    return next((domain for domain in domains() if operation in domain.OPERATIONS), None)


def validate_arguments(schema: Mapping[str, Any], arguments: Any) -> dict[str, Any]:
    """Transport schema subset for declared domain DTOs; Manager Tool validation stays unchanged."""
    def check(spec: Mapping[str, Any], value: Any) -> None:
        kinds = spec.get("type", [])
        kinds = [kinds] if isinstance(kinds, str) else kinds
        matches = {"null": value is None, "string": isinstance(value, str), "boolean": isinstance(value, bool),
                   "integer": type(value) is int, "number": type(value) in (int, float) and math.isfinite(value),
                   "object": isinstance(value, dict), "array": isinstance(value, list)}
        if kinds and not any(matches.get(kind, False) for kind in kinds):
            raise ValueError
        if "enum" in spec and not any(type(value) is type(item) and value == item for item in spec["enum"]):
            raise ValueError
        if "const" in spec and (type(value) is not type(spec["const"]) or value != spec["const"]):
            raise ValueError
        for union in ("oneOf", "anyOf"):
            if union in spec:
                count = 0
                for variant in spec[union]:
                    try:
                        check(variant, value)
                        count += 1
                    except ValueError:
                        pass
                if (union == "oneOf" and count != 1) or count == 0:
                    raise ValueError
        if isinstance(value, dict):
            props = spec.get("properties", {})
            if any(name not in value for name in spec.get("required", [])):
                raise ValueError
            for name, item in value.items():
                child = props.get(name, spec.get("additionalProperties", True))
                if child is False:
                    raise ValueError
                if isinstance(child, Mapping):
                    check(child, item)
        if isinstance(value, list):
            if not spec.get("minItems", 0) <= len(value) <= spec.get("maxItems", math.inf):
                raise ValueError
            for item in value:
                check(spec.get("items", {}), item)
        if isinstance(value, str):
            if not spec.get("minLength", 0) <= len(value) <= spec.get("maxLength", math.inf):
                raise ValueError
            if "pattern" in spec and re.search(spec["pattern"], value) is None:
                raise ValueError
        if type(value) in (int, float):
            if not math.isfinite(value) or not spec.get("minimum", -math.inf) <= value <= spec.get("maximum", math.inf):
                raise ValueError

    try:
        if not isinstance(arguments, dict):
            raise ValueError
        check({**schema, "additionalProperties": False}, arguments)
    except (ValueError, TypeError):
        raise OpError(ErrorCode.INVALID, "the request does not match the declared schema") from None
    return dict(arguments)


_STREAM_EVENTS = ("Events, in order: accepted {conversation_id, message_id, manager_id}; delta {text} and status "
                  "{label}, any number; final {text, outcome}; heartbeat {} every 15 seconds; timeout "
                  "{message} when the stream ran out of time (the reply is still written to the conversation).")
_CLIENT_CHAT_EVENTS = {"type": "string", "x-looper-events": {
    name: {"data": _object(dict.fromkeys(fields, _STR), closed=True)} for name, fields in (
        ("accepted", ("conversation_id", "message_id", "manager_id")), ("delta", ("text",)),
        ("status", ("label",)), ("final", ("text", "outcome")), ("heartbeat", ()), ("timeout", ("message",)))}}
_CLIENT_CHAT_EVENTS["x-looper-events"]["system.event"] = {"data": _object({"type": _STR})}


def _responses(operation: Operation) -> dict[str, Any]:
    ok: dict[str, Any]
    if operation.operation_id == "openapi":
        ok = {"description": "The OpenAPI document.", "content": {"application/json": {"schema": operation.result}}}
    elif operation.stream:
        ok = {"description": operation.stream_description or (
            _STREAM_EVENTS if operation.operation_id == "chat.send" else operation.description),
              "content": {"text/event-stream": {"schema": operation.stream_events or _CLIENT_CHAT_EVENTS}}}
    else:
        ok = {"description": "ok", "content": {"application/json": {"schema": {"allOf": [
            {"$ref": "#/components/schemas/OpOk"}, {"type": "object", "properties": {"result": dict(operation.result)}}]}}}}
    responses: dict[str, Any] = {"200": ok}
    if operation.confirms:
        responses["202"] = {"description": "needs_confirmation: the calling client confirms its own request with POST /confirm "
                                            "and the confirmation_id; this is not an operator approval",
                            "content": {"application/json": {"schema": {
                                "$ref": "#/components/schemas/OpNeedsConfirmation"}}}}
    if operation.client_confirm.who is ClientConfirm.OPERATOR:
        responses["202"] = {"description": "needs_confirmation, or pending_operator when the call carries what only "
                                           "the operator confirms: nothing was applied; the operator confirms it, "
                                           "and the client reads the outcome with client_requests.status",
                            "content": {"application/json": {"schema": {"oneOf": [
                                {"$ref": "#/components/schemas/OpNeedsConfirmation"},
                                _object({"status": {"const": "pending_operator"}, "request_id": _STR,
                                         "expires_at": _STR, "shown": _array(_STR)}, closed=True)]}}}}
    responses["default"] = {"description": "error", "content": {"application/json": {"schema": {
        "$ref": "#/components/schemas/OpError"}}}}
    return responses


def _path_item(operation: Operation) -> dict[str, Any]:
    item: dict[str, Any] = {"operationId": operation.operation_id, "summary": operation.summary,
                            "description": operation.description}
    for key, value in (("x-looper-tool", operation.tool), ("x-looper-action", operation.action),
                       ("x-looper-risk", operation.risk)):
        if value:
            item[key] = value
    if operation.hand:
        item["x-looper-cli-hand"] = True
    if not operation.cli:
        item["x-looper-cli"] = False
    if operation.operator_only:
        item["x-looper-operator-only"] = True
    if operation.client_confirm.who is ClientConfirm.OPERATOR:
        item["x-looper-client-confirm"] = {"who": "operator", "fields": sorted(operation.client_confirm.fields)}
    if operation.method == "POST":
        item["parameters"] = [{"name": "X-Looper-Session", "in": "header", "required": False,
                               "description": "Confirmations belong to this session of the client (default: "
                                              "'default').",
                               "schema": {"type": "string", "pattern": SESSION_PATTERN}}]
    if operation.request is not None:
        item["requestBody"] = {"required": True, "content": {"application/json": {
            "schema": copy.deepcopy(dict(operation.request))}}}
    item["responses"] = _responses(operation)
    return {operation.method.lower(): item}


def document(tools: Sequence[Tool] | None = None) -> dict[str, Any]:
    """The OpenAPI 3.1 document of the operations (``tools``: the client catalog by default)."""
    if tools is None:
        return _default_document()
    return _document(operations(tools))


@functools.cache
def _default_document_for(state: tuple[Any, ...]) -> dict[str, Any]:
    return _document(operations())


def _default_document() -> dict[str, Any]:
    return _default_document_for(optional_capabilities.v1_state_key())


_default_document.cache_clear = _default_document_for.cache_clear  # type: ignore[attr-defined]


def _document(ops: Sequence[Operation]) -> dict[str, Any]:
    paths: dict[str, Any] = {}
    for operation in ops:
        paths.setdefault(operation.path.removeprefix(PREFIX), {}).update(_path_item(operation))
    return {
        "openapi": "3.1.0",
        "info": {"title": "Looper API", "version": looper.__version__, "x-looper-api": API_VERSION,
                 "description": "Complete public v1 dashboard and client operations. The retained private "
                                "/api/agent/v1 transport uses separate Manager, Planner and run tokens; "
                                "it is not a dashboard or client API. /login, /logout and static delivery "
                                "remain browser authentication and document routes."},
        "servers": [{"url": PREFIX}],
        "security": [{"bearer": []}],
        "paths": paths,
        "components": {
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
            "schemas": {
                **{name: schema for domain in _active_domains() for name, schema in getattr(domain, "SCHEMAS", {}).items()},
                "ErrorCode": {"type": "string", "enum": [code.value for code in ErrorCode]},
                "OpError": _object({"status": {"const": "error"}, "error": _object({
                    "code": {"$ref": "#/components/schemas/ErrorCode"}, "message": _STR, "field": _STR,
                    "details": _object({"manager_id": _STR, "state": _STR, "phase": _NULL_STR,
                                        "method": _NULL_STR, "current_version": _INT, "current_run_no": _INT,
                                        "requested_runtime": _STR, "supported": _STR, "reason": _STR,
                                        "reasons": _array(_STR), "affected_uses": _array(_STR),
                                        "branch": _STR, "dirty_files": _array(_STR),
                                        "unmerged_commits": _array(_STR), "worktree_path": _STR},
                                       [], closed=True)}, ["code", "message"])}),
                "OpOk": _object({"status": {"const": "ok"}, "result": _OBJ, "notes": _array(_STR)},
                                ["status", "result"]),
                "OpNeedsConfirmation": _object({
                    "status": {"const": "needs_confirmation"}, "confirmation_id": _STR,
                    "expires_in_seconds": _INT, "impact": _STR}),
            },
        },
    }


@functools.cache
def _index_for(state: tuple[Any, ...]) -> dict[tuple[str, str], Operation]:
    return {(op.method, op.path): op for op in operations()}


def _index() -> dict[tuple[str, str], Operation]:
    return _index_for(optional_capabilities.v1_state_key())


_index.cache_clear = _index_for.cache_clear  # type: ignore[attr-defined]


def find(method: str, path: str) -> Operation | None:
    """The operation for a request: exact path and method."""
    return _index().get((method, path))


def allowed_method(path: str) -> str | None:
    """The method an operation at ``path`` has, for the 405 of a request with another."""
    return next((m for (m, p) in _index() if p == path), None)
