"""What an API client may change: one typed table, four classes, default deny.

CHANGES TO THIS FILE NEED REVIEW: every ``ALLOW_OWN`` or ``ALLOW`` entry lets an API client (a token, not the
operator) write something without the operator, and every ``NEVER`` entry or field is a change a client may not even
request. Add or move one only with its reason and the arguments it may carry; tests/test_client_policy.py enumerates
every registry a client reaches and fails until a new write is in ``POLICY``.

``POLICY`` is the one declaration of what a client may do; the request-and-confirm flow for clients derives which
calls it may route to the operator from it (``AWAIT_REQUEST``), and nothing else declares that. Its classes:

- ``ALLOW_OWN``: input for, and control of, a task of the client's own — a task whose creating client is exactly this
  client (a task with no creating client, an older or the operator's one, is not) — and creating one in an existing
  project with a requirement and a title only.
- ``ALLOW``: a few writes that carry no text that reaches a model and change no configuration, the client's own
  conversation, and its confirmation of a call this table let through.
- ``AWAIT_REQUEST``: the operator's change, refused today; the request-and-confirm flow will route it to the operator.
- ``NEVER``: the operator's alone, now and later: never requestable. A call that carries any ``NEVER`` field (one of
  ``Rule.never``) is refused whole, whatever its other fields are, with a message that names what the field is.

A client's reads are not judged, except the ``NEVER`` entries among them (configuration export and the system check).
Operators are not affected.

``refusal`` is the one decision. Every place a client principal reaches asks it, before arguments are validated, a
body is read, an impact is asked or a pending confirmation is registered: the ``/api/v1`` dispatch (domain, tool,
online and hand operations and the upload, ``http_server._respond_v1``), the tool calls of a turn that carries a
client (``ManagerOps.call``) and a configuration import (``config_imports.authorize``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..api_v1 import Operation
    from . import Tool

MESSAGE = "This change needs the operator: use the dashboard, or the CLI with the operator token."


class Class(str, Enum):
    """What an API client may do with an operation."""

    ALLOW_OWN = "allow_own"  # only on a task of its own (``tasks.client_id`` is this client), or creating one
    ALLOW = "allow"  # without the operator
    AWAIT_REQUEST = "await_request"  # refused today; the request-and-confirm flow will route it to the operator
    NEVER = "never"  # the operator's alone; never requestable


class Never(str, Enum):
    """What a ``NEVER`` operation or field changes; the refusal names it, so a caller does not retry blindly."""

    CONFIGURATION_EXPORT = "configuration export"
    CONFIGURATION_IMPORT = "configuration import"
    SYSTEM_CHECK = "system check"
    PROVIDER = "provider endpoints and environment"
    GATEWAY = "gateway aliases"
    MODEL_ROUTING = "model routing"
    COMMAND = "executable command"
    ENVIRONMENT = "environment variables"
    CONCURRENCY = "concurrency"
    WORKSPACE_DISCARD = "workspace discard"
    SCHEDULE_CURSOR = "schedule cursor"
    OPERATOR_CONVERSATION = "the operator's conversation"


def never_message(what: Never) -> str:
    """The refusal of a call that carries ``what``."""
    return (f"Not available to API clients ({what.value}): only the operator makes this change, in the dashboard or "
            "the CLI with the operator token.")


class Target(str, Enum):
    """What an ``ALLOW_OWN`` call acts on."""

    OWN_TASK = "own_task"  # ``task_id`` names a task this client created
    NEW_TASK = "new_task"  # it creates a task, the client's own, in an existing project (``project``/``project_id``)


@dataclass(frozen=True)
class Rule:
    kind: Class
    reason: str  # why, in a few words; reviewed with the entry
    fields: frozenset[str] | None = None  # ALLOW/ALLOW_OWN: the top-level arguments it may carry; None: any
    target: Target | None = None  # ALLOW_OWN: what it acts on
    what: Never | None = None  # NEVER: what it changes
    # argument path ("a" or "a.b") -> what it changes: a call that carries one is refused whole
    never: Mapping[str, Never] = field(default_factory=lambda: MappingProxyType({}))


def _rule(kind: Class, reason: str, **kwargs: Any) -> Rule:
    if "never" in kwargs:
        kwargs["never"] = MappingProxyType(dict(kwargs["never"]))
    return Rule(kind, reason, **kwargs)


def _own(reason: str, fields: set[str], target: Target = Target.OWN_TASK,
         never: Mapping[str, Never] | None = None) -> Rule:
    return _rule(Class.ALLOW_OWN, reason, fields=frozenset(fields), target=target, never=never or {})


def _allow(reason: str, fields: set[str] | None) -> Rule:
    return _rule(Class.ALLOW, reason, fields=frozenset(fields) if fields is not None else None)


def _never(what: Never, reason: str) -> Rule:
    return _rule(Class.NEVER, reason, what=what)


def _later(reason: str, never: Mapping[str, Never] | None = None) -> Rule:
    return _rule(Class.AWAIT_REQUEST, reason, never=never or {})


def _paths(prefix: str, names: Mapping[str, Never]) -> dict[str, Never]:
    return {f"{prefix}{name}": what for name, what in names.items()}


# Fields that are NEVER wherever an operation carries them (under the prefix its schema puts them).
_AGENT_SETTINGS = {"profile_id": Never.MODEL_ROUTING, "env": Never.ENVIRONMENT, "max_concurrency": Never.CONCURRENCY}
_SCHEDULE = {"command": Never.COMMAND, "gate_command": Never.COMMAND, "env": Never.ENVIRONMENT,
             "env_file": Never.ENVIRONMENT}
_PROFILE = {"model_id": Never.MODEL_ROUTING, "runtime_id": Never.MODEL_ROUTING, "fallback_profile_id": Never.MODEL_ROUTING}
_PROJECT = {"wait_commands": Never.COMMAND}
_SETTINGS = {"gateway": Never.GATEWAY, **_paths("values.", {"profile": Never.MODEL_ROUTING, "env": Never.ENVIRONMENT,
                                                           "max_concurrency": Never.CONCURRENCY})}

_TASK = {"task_id"}
_LATER_PLAIN = {
    # Agent Profiles' prompts and settings, and the profiles a task or session uses
    "manager_session.select_profile": "the profile a Manager session uses",
    # global and project role prompts and templates
    "roles.reset_prompt": "a global role prompt", "role_templates.put": "a role template",
    "role_templates.delete": "a role template",
    # the operator's settings
    "chat_settings.update": "chat settings",
    "gate_settings.update": "gate settings", "processor_settings.update": "processor settings",
    "scheduler_settings.update": "scheduler settings", "wait_settings.update": "wait settings",
    "channel_configs.delete": "a channel", "agent_profiles.delete": "an Agent Profile",
    "profiles.delete": "an Agent Profile",
    # skills, catalog and installs
    "project_skills.add": "a project skill", "project_skills.update": "a project skill",
    "project_skills.delete": "a project skill", "catalog.install": "an install", "catalog.update": "an install",
    "catalog.uninstall": "an install", "catalog_items.delete": "a catalog item",
    "catalog_sources.create_skill": "a catalog skill", "catalog_sources.upload": "a catalog upload",
    "catalog_sources.git_import": "a catalog import", "installs.create": "an install",
    "installs.update": "an install", "installs.delete": "an install",
    # Managers and their templates
    "managers.delete": "a Manager", "manager_templates.put": "a Manager template",
    "manager_templates.delete": "a Manager template",
    # projects and their knowledge
    "projects.delete": "a project", "projects.move": "a project's directory", "project_admin.delete": "a project",
    "project_admin.move_dir": "a project's directory", "project_knowledge.add": "project knowledge",
    "project_knowledge.update": "project knowledge", "project_knowledge.confirm_draft": "project knowledge",
    "project_knowledge.delete": "project knowledge", "project_knowledge.discard_draft": "project knowledge",
    # a task's requirement, configuration, roles and the rest beyond own-task input and control
    "task_update": "a task's requirement, title, directory or profiles",
    "tasks.requirement_update": "a task's requirement", "tasks.configure": "a task's configuration",
    "tasks.advisor_profile": "a task's advisor profile",
    "tasks.role_update": "a task's role", "tasks.move": "a task's project", "tasks.continue": "a task's continuation",
    "tasks.delete": "a task", "waits.resume": "a task's wait", "waits.cancel": "a task's wait",
    # schedules other than the Planner session reset
    "schedules.delete": "a schedule", "schedules.enable": "a schedule", "schedules.disable": "a schedule",
    "schedules.run": "a schedule run", "schedules.reset_planner_session": "a schedule's Planner session",
    "schedule_admin.delete": "a schedule", "schedule_admin.run": "a schedule run",
    "schedule_admin.confirm_target": "a schedule's push target",
    # built-in system incidents ledger
    "incidents.acknowledge": "a system incident's acknowledgement state",
    "incidents.resolve": "a system incident's resolution state",
    # unified work items ledger and needs-you decision cards
    "work_items.create": "a unified work item",
    "work_items.update": "a unified work item",
    "work_items.comment": "a work item's event log",
    "work_items.link": "a work item's polymorphic links",
    "work_items.set_status": "a work item's lifecycle status",
    "work_items.answer": "a needs-you work item's human decision",
    "work_items.done": "a work item's completion state",
    "work_items.cancel": "a work item's cancellation state",
    # async bot mail settings and threads (v2.19.0 Track A)
    "bot_mail.settings_set": "the Async Bot Mail feature switch and max_hops limit",
    "bot_mail.send": "an Async Bot Mail thread and wakeup",
    "bot_mail.reply": "a reply on an Async Bot Mail thread",
    "bot_mail.thread_close": "an Async Bot Mail thread's closed state",
    # multi-bot group rooms (v2.19.0 Track B)
    "bot_rooms.settings_set": "the Multi-Bot Group Rooms feature switch and fanout/round defaults",
    "bot_rooms.create": "a Multi-Bot Group Room and its initial membership",
    "bot_rooms.members_update": "a Multi-Bot Group Room's membership, roles, or mute settings",
    "bot_rooms.post": "a message and bounded wakeup in a Multi-Bot Group Room",
    "bot_rooms.archive": "a Multi-Bot Group Room's archived state",
}

POLICY: Mapping[str, Rule] = MappingProxyType({
    # ALLOW_OWN: a task of its own, created with a requirement and a title in an existing project; no project fields,
    # Agent Profile, directory or task configuration (those wait for the operator). ``start: false`` is normalized
    # away as a no-op (``_without_noop_start``); ``start: true`` stays outside the allowed fields.
    "task_create": _own("create its own task", {"requirement", "title", "project", "manager_id"}, Target.NEW_TASK),
    "tasks.create": _own("create its own task", {"requirement", "project_id"}, Target.NEW_TASK,
                         _paths("project.", _PROJECT)),
    "task_instruct": _own("its own task's supplement", {"task_id", "text"}),
    **{f"task_control.{action}": _own("control its own task", _TASK)
       for action in ("start", "stop", "restart", "start_over", "cancel")},
    **{f"gates.{action}": _own("answer its own task's gate", {"task_id", "gate", "text", "agenda_item", "option"})
       for action in ("reply", "end")},
    # ALLOW
    "chat.send": _allow("its own conversation", None),
    "confirm": _allow("runs only a call this table let through, for the same client and session", None),
    "runtimes.probe": _allow("no text, no configuration", {"runtime_id"}),
    "schedule_admin.reset_planner_session": _allow("no text, no configuration", {"schedule_id"}),
    # NEVER, whole operations
    "config.export": _never(Never.CONFIGURATION_EXPORT, "the operator's configuration, secrets included"),
    "config_export": _never(Never.CONFIGURATION_EXPORT, "writes an export of the operator's configuration"),
    **{f"config.{action}": _never(Never.CONFIGURATION_IMPORT, "replaces the operator's configuration")
       for action in ("import_preview", "import_upload", "import_apply", "import_cancel")},
    "system.check": _never(Never.SYSTEM_CHECK, "the operator's installation"),
    **{name: _never(Never.PROVIDER, "a provider's endpoints and environment")
       for name in ("providers.register", "providers.update")},
    **{name: _never(Never.MODEL_ROUTING, "model ids and routing")
       for name in ("models.create", "models.update", "models.delete", "model_uses.set", "model_uses.clear",
                    "allowed_profiles.replace", "settings.allowed_profiles",
                    "model_modes.create", "model_modes.update", "model_modes.delete", "model_modes.copy",
                    "model_modes.switch", "model_modes.save_current")},
    "settings.gateway": _never(Never.GATEWAY, "gateway aliases"),
    "concurrency": _never(Never.CONCURRENCY, "how many runs start on this machine"),
    "workspaces.discard": _never(Never.WORKSPACE_DISCARD, "discards a task's work"),
    # the Manager's chat-only tools: a gate reply relays the operator's message; a confirmation is the operator's
    "looper_task_gate_reply": _never(Never.OPERATOR_CONVERSATION, "relays the operator's answer"),
    "looper_confirm": _never(Never.OPERATOR_CONVERSATION, "the operator's confirmation"),
    # AWAIT_REQUEST, with the NEVER fields a call of it may carry
    "profiles.create": _later("an Agent Profile", _PROFILE),
    "profiles.update": _later("an Agent Profile", _paths("fields.", _PROFILE)),
    **{name: _later("an Agent Profile", {"model": Never.MODEL_ROUTING, "runtime": Never.MODEL_ROUTING,
                                         "fallback_profile_id": Never.MODEL_ROUTING})
       for name in ("agent_profiles.create", "agent_profiles.update")},
    "roles.update": _later("a global role", {"fields.extra_args": Never.COMMAND}),
    **{name: _later("agent settings", _paths("values.", _AGENT_SETTINGS))
       for name in ("agent_settings.update_system", "agent_settings.update_role", "project_agent_settings.update",
                    "project_agent_settings.update_role")},
    **{f"settings.{action}": _later("the operator's settings", _SETTINGS)
       for action in ("set", "knowledge_vault", "llmrec", "scheduler", "waits")},
    **{name: _later("a schedule", _paths("fields.", _SCHEDULE))
       for name in ("schedules.create", "schedules.update", "schedule_admin.create", "schedule_admin.update")},
    "schedule_admin.reset_cursor": _later("a schedule's cursor", {"after": Never.SCHEDULE_CURSOR}),
    "managers.create": _later("a Manager", {"profile_id": Never.MODEL_ROUTING}),
    "managers.update": _later("a Manager", {"fields.profile_id": Never.MODEL_ROUTING}),
    **{name: _later("a project", _PROJECT) for name in ("projects.create", "projects.update", "project_admin.create")},
    "project_admin.update": _later("a project", _paths("fields.", _PROJECT)),
    "tasks.agents": _later("a task's profiles and prompt modes", {"concurrency": Never.CONCURRENCY}),
    **{name: _later(reason) for name, reason in _LATER_PLAIN.items()},
})

# Operations whose declared risk does not say whether they write.
UNDECLARED_READS = frozenset({"openapi", "whoami", "chat.messages", "chat.conversations", "system.check",
                              "config.export"})
DECLARED_READ_WRITES = frozenset({"config.import_upload"})  # stages an uploaded file

# A configuration import's sections: a client's import is NEVER whatever it carries (``import_refusal``).
IMPORT_SECTIONS = frozenset({"catalog", "channels", "installs", "managers", "profiles", "projects", "runtimes",
                             "settings", "workflows", "gateway", "models", "providers", "secrets", "modes"})
IMPORT_METADATA = frozenset({"format", "exported_at", "looper_version"})


def requestable(operation_id: str) -> bool:
    """Whether the request-and-confirm flow may route a client's call of ``operation_id`` to the operator."""
    rule = POLICY.get(operation_id)
    return rule is not None and rule.kind is Class.AWAIT_REQUEST


def writes(operation: Operation) -> bool:
    """Whether an ``/api/v1`` operation's call changes something, as this policy judges it."""
    if operation.operation_id in DECLARED_READ_WRITES:
        return True
    if operation.risk is None:
        return operation.operation_id not in UNDECLARED_READS
    return operation.risk != "read"


def tool_operation(tool: Tool, arguments: Mapping[str, Any]) -> str:
    """The ``/api/v1`` operation id a tool call is (``api_v1.tool_operations``); a chat-only Manager tool keeps its
    own name."""
    from .clients import MANAGER_ONLY

    if tool.name in MANAGER_ONLY:
        return tool.name
    base = tool.name.removeprefix("looper_")
    return f"{base}.{arguments.get('action')}" if "action" in (tool.schema.get("required") or ()) else base


def _carries(arguments: Mapping[str, Any], path: str) -> bool:
    head, _, rest = path.partition(".")
    if head not in arguments:
        return False
    return not rest or (isinstance(arguments[head], Mapping) and _carries(arguments[head], rest))


def never_field(operation_id: str, arguments: Mapping[str, Any]) -> Never | None:
    """What the first ``NEVER`` field a call of ``operation_id`` carries changes; None when it carries none."""
    rule = POLICY.get(operation_id)
    paths = rule.never if rule is not None else {}
    return next((what for path, what in paths.items() if _carries(arguments, path)), None)


# The Manager tool's task creation is the only creation whose schema carries ``start`` (the domain
# ``tasks.create`` has no such field, so its closed-schema validation already refuses it). A client's task is
# created ready and can never be started in the creation call, so an explicit ``start: false`` is just the default.
_TASK_CREATE = "task_create"


def _without_noop_start(operation_id: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    """Drop a task creation's ``start`` when it is the typed boolean False: the same as not sending it, because a
    client-created task never starts anyway. Any other value (``true``, a string, a number, null) stays in place so
    the field check refuses it. The caller's mapping is never mutated."""
    if operation_id == _TASK_CREATE and arguments.get("start") is False:
        return {key: value for key, value in arguments.items() if key != "start"}
    return arguments


async def refusal_with_reason(
    operation_id: str,
    arguments: Any,
    *,
    client_id: str | None,
    write: bool,
    allow_request: bool = False,
) -> tuple[str, str] | None:
    """The refusal message and structured diagnostic code for an API client's call of ``operation_id``; None when allowed."""
    rule = POLICY.get(operation_id)
    if rule is not None and rule.what is not None:  # a NEVER operation, read or write
        return never_message(rule.what), f"never_op:{rule.what.name.lower()}"
    if not write:
        return None
    arguments = arguments if isinstance(arguments, Mapping) else {}
    if (what := never_field(operation_id, arguments)) is not None:  # refused whole, whatever else it carries
        return never_message(what), f"never_field:{what.name.lower()}"
    if rule is None:
        return MESSAGE, "unclassified_write"
    if rule.kind is Class.AWAIT_REQUEST:
        return None if allow_request else (MESSAGE, "await_request")
    arguments = _without_noop_start(operation_id, arguments)  # start=false on a creation is a no-op
    if rule.fields is not None and not set(arguments) <= rule.fields:
        extra = ",".join(sorted(str(k) for k in (set(arguments) - rule.fields)))[:80]
        return MESSAGE, f"disallowed_fields:{extra}"
    if rule.target is Target.OWN_TASK and not await _own_task(arguments.get("task_id"), client_id):
        return MESSAGE, "not_own_task"
    if rule.target is Target.NEW_TASK and not await _existing_project(arguments):
        return MESSAGE, "unknown_or_missing_project"
    return None


async def refusal(operation_id: str, arguments: Any, *, client_id: str | None, write: bool,
                  allow_request: bool = False) -> str | None:
    """The refusal message for an API client's call of ``operation_id``; None when it may make it. ``write`` is the
    call's class from its typed declaration (``writes``, or a tool's ``risk_of``). Reads pass, except ``NEVER``
    ones. When ``allow_request`` is True (a call whose ``ClientConfirmRule`` stores it as a pending request for the
    operator), an ``AWAIT_REQUEST`` call that carries no ``NEVER`` field passes through to ``ClientOps``."""
    found = await refusal_with_reason(
        operation_id, arguments, client_id=client_id, write=write, allow_request=allow_request,
    )
    return found[0] if found is not None else None


async def _own_task(task_id: Any, client_id: str | None) -> bool:
    """Whether the task's creating client is exactly ``client_id`` (a task without one is nobody's own)."""
    from ...db import tasks as db_tasks

    if not client_id or not isinstance(task_id, str) or not task_id:
        return False
    task = await db_tasks.get_task(task_id)
    return task is not None and task.get("client_id") == client_id


async def _existing_project(arguments: Mapping[str, Any]) -> bool:
    """Whether a task creation names a project that exists (by name for the tool, by id for the domain operation);
    a client creates no project, and a creation that names none is not judged its own."""
    from ...db import projects as db_projects
    from .. import projects

    if "project_id" in arguments:
        project_id = arguments["project_id"]
        return isinstance(project_id, str) and bool(project_id) and await db_projects.get_project(project_id) is not None
    name = arguments.get("project")
    if not isinstance(name, str) or not name.strip():
        return False
    return await db_projects.find_project_by_name(projects.project_name(name)) is not None


def import_refusal(data: Mapping[str, Any]) -> str | None:
    """The refusal message for a configuration import an API client stages or applies: any section is the
    operator's alone; None for a document of metadata only."""
    if any(key not in IMPORT_METADATA for key in data):
        return never_message(Never.CONFIGURATION_IMPORT)
    return None
