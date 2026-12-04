"""What an API client may change: default deny, with a typed allowlist.

CHANGES TO THIS FILE NEED REVIEW: every entry of ``ALLOWED`` lets an API client (a token, not the operator) write
something without the operator. Add one only with its reason, the arguments it may carry and whether it acts on the
client's own task; tests/test_client_policy.py enumerates every registry and fails until a new write is classified.

An API client reads what it could read before. Its writes are refused unless ``ALLOWED`` lists them: input for a
task of its own (creating it in an existing project, its supplement, its gate answers), control of a task it created,
and a few writes that carry no text and change no configuration. Everything else waits for the operator, in the
dashboard or the CLI with the operator token; a request-and-confirm flow for clients is to follow for the changes in
``REFUSED`` marked ``LATER``. Operators are not affected.

``refusal`` is the one decision. Every place a client principal reaches asks it, before arguments are validated, a
body is read, an impact is asked or a pending confirmation is registered: the ``/api/v1`` dispatch (domain, tool,
online and hand operations and the upload, ``http_server._respond_v1``), the client's chat session
(``ManagerOps.call``) and a configuration import (``config_imports.authorize``, by section).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..api_v1 import Operation
    from . import Tool

MESSAGE = "This change needs the operator: use the dashboard, or the CLI with the operator token."


class Reason(str, Enum):
    """Why a client may make a write without the operator."""

    OWN_TASK_INPUT = "own_task_input"  # a task of its own: created in an existing project, its supplement
    OWN_TASK_CONTROL = "own_task_control"  # start, stop, restart, start over or cancel a task it created
    OWN_TASK_GATE = "own_task_gate"  # answer or end a user gate of a task it created
    OWN_CONVERSATION = "own_conversation"  # its own conversation, always in its own allowlist session
    OWN_CONFIRMATION = "own_confirmation"  # runs only a call this gate let through, for the same client and session
    NO_TEXT = "no_text"  # carries no text that reaches a model and changes no configuration


@dataclass(frozen=True)
class Grant:
    reason: Reason
    fields: frozenset[str] | None  # the top-level arguments the call may carry; None: what the schema allows
    own_task: bool = False  # ``task_id`` names a task this client created
    existing_project: bool = False  # a ``project`` it names exists (a client creates no project)


_TASK = frozenset({"task_id"})
_CREATE = frozenset({"requirement", "title", "project", "work_dir", "workspace_mode", "base", "goal_id", "workflow",
                     "start", "template", "inputs"})  # a template and its inputs are the operator's own definition

ALLOWED: Mapping[str, Grant] = MappingProxyType({
    # own task input: no project fields, no Agent Profile choice, no task configuration
    "task_create": Grant(Reason.OWN_TASK_INPUT, _CREATE, existing_project=True),
    "tasks.create": Grant(Reason.OWN_TASK_INPUT, frozenset({
        "requirement", "project_id", "work_dir", "workspace_mode", "base", "goal_id", "workflow"})),
    "task_instruct": Grant(Reason.OWN_TASK_INPUT, frozenset({"task_id", "text"}), own_task=True),
    # own task control
    **{f"task_control.{action}": Grant(Reason.OWN_TASK_CONTROL, _TASK, own_task=True)
       for action in ("start", "stop", "restart", "start_over", "cancel")},
    # own task's gates
    **{f"gates.{action}": Grant(Reason.OWN_TASK_GATE, frozenset({"task_id", "gate", "text", "agenda_item", "option"}),
                                own_task=True) for action in ("reply", "end")},
    "chat.send": Grant(Reason.OWN_CONVERSATION, None),
    "confirm": Grant(Reason.OWN_CONFIRMATION, None),
    # no text, no configuration
    "runtimes.probe": Grant(Reason.NO_TEXT, frozenset({"runtime_id"})),
    "schedule_admin.reset_planner_session": Grant(Reason.NO_TEXT, frozenset({"schedule_id"})),
})


class Refusal(str, Enum):
    """Why a client's write is refused (all of them are, whatever the class)."""

    LATER = "later"  # the operator's change; the request-and-confirm flow for clients may cover it
    NEVER = "never"  # operator only, also later: provider endpoints and env, gateway aliases, model routing, commands


_NEVER = frozenset({
    "providers.register", "providers.update", "models.create", "models.update", "models.delete",
    "model_uses.set", "model_uses.clear", "settings.gateway",
    # a schedule's command, gate command and environment are executed
    "schedules.create", "schedules.update", "schedule_admin.create", "schedule_admin.update",
})
_LATER = frozenset({
    # Agent Profiles, global and project role and harness prompts, settings
    "agent_profiles.create", "agent_profiles.update", "agent_profiles.delete", "profiles.create", "profiles.update",
    "profiles.delete", "allowed_profiles.replace", "settings.allowed_profiles", "manager_session.select_profile",
    "roles.update", "roles.reset_prompt", "agent_settings.update_system", "agent_settings.update_role",
    "project_agent_settings.update", "project_agent_settings.update_role", "role_templates.put",
    "role_templates.delete", "settings.set", "settings.knowledge_vault", "settings.llmrec", "settings.scheduler",
    "settings.waits", "chat_settings.update", "gate_settings.update", "processor_settings.update",
    "scheduler_settings.update", "wait_settings.update", "concurrency", "channel_configs.delete",
    # skills, catalog and installs
    "project_skills.add", "project_skills.update", "project_skills.delete", "catalog.install", "catalog.update",
    "catalog.uninstall", "catalog_items.delete", "catalog_sources.create_skill", "catalog_sources.upload",
    "catalog_sources.git_import", "installs.create", "installs.update", "installs.delete",
    # Managers and their templates
    "managers.create", "managers.update", "managers.delete", "manager_templates.put", "manager_templates.delete",
    # projects and their knowledge
    "projects.create", "projects.update", "projects.delete", "projects.move", "project_admin.create",
    "project_admin.update", "project_admin.delete", "project_admin.move_dir", "project_knowledge.add",
    "project_knowledge.update", "project_knowledge.confirm_draft", "project_knowledge.delete",
    "project_knowledge.discard_draft",
    # a task's requirement, configuration, agents, roles, workspace and the rest beyond own-task input and control
    "task_update", "tasks.requirement_update", "tasks.configure", "tasks.agents", "tasks.role_update", "tasks.move",
    "tasks.continue", "tasks.delete", "waits.resume", "waits.cancel", "workspaces.discard",
    # schedules other than the Planner session reset
    "schedules.delete", "schedules.enable", "schedules.disable", "schedules.run", "schedules.reset_planner_session",
    "schedule_admin.delete", "schedule_admin.run", "schedule_admin.confirm_target", "schedule_admin.reset_cursor",
    # configuration import
    "config.import_preview", "config.import_upload", "config.import_apply", "config.import_cancel",
    # the Manager's chat-only tools: a gate reply relays the operator's message; a confirmation is the operator's
    "looper_task_gate_reply", "looper_confirm",
})
REFUSED: Mapping[str, Refusal] = MappingProxyType({
    **dict.fromkeys(sorted(_LATER), Refusal.LATER), **dict.fromkeys(sorted(_NEVER), Refusal.NEVER)})

# Operations whose declared risk does not say whether they write.
UNDECLARED_READS = frozenset({"openapi", "whoami", "chat.messages", "chat.conversations", "system.check",
                              "config.export"})
DECLARED_READ_WRITES = frozenset({"config.import_upload"})  # stages an uploaded file

# A configuration import's sections; every one is the operator's (``import_refusal``). The rest is metadata.
IMPORT_SECTIONS: Mapping[str, Refusal] = MappingProxyType({
    **dict.fromkeys(("catalog", "channels", "installs", "managers", "profiles", "projects", "runtimes", "settings",
                     "workflows"), Refusal.LATER),
    **dict.fromkeys(("gateway", "models", "providers", "secrets"), Refusal.NEVER)})
IMPORT_METADATA = frozenset({"format", "exported_at", "looper_version"})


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


async def refusal(operation_id: str, arguments: Any, *, client_id: str | None, write: bool) -> str | None:
    """The refusal message for an API client's call of ``operation_id``; None when it may make it. ``write`` is the
    call's class from its typed declaration (``writes``, or a tool's ``risk_of``). Reads pass."""
    if not write:
        return None
    grant = ALLOWED.get(operation_id)
    if grant is None:
        return MESSAGE
    arguments = arguments if isinstance(arguments, Mapping) else {}
    if grant.fields is not None and not set(arguments) <= grant.fields:
        return MESSAGE
    if grant.own_task and not await _own_task(arguments.get("task_id"), client_id):
        return MESSAGE
    if grant.existing_project and "project" in arguments and not await _existing_project(arguments["project"]):
        return MESSAGE
    return None


async def _own_task(task_id: Any, client_id: str | None) -> bool:
    from ...db import tasks as db_tasks

    if not client_id or not isinstance(task_id, str) or not task_id:
        return False
    task = await db_tasks.get_task(task_id)
    return task is not None and task.get("client_id") == client_id


async def _existing_project(name: Any) -> bool:
    from ...db import projects as db_projects
    from .. import projects

    if not isinstance(name, str) or not name.strip():
        return False
    return await db_projects.find_project_by_name(projects.project_name(name)) is not None


def import_refusal(data: Mapping[str, Any]) -> str | None:
    """The refusal message for a configuration import an API client stages or applies: any section is the
    operator's; None for a document of metadata only."""
    return MESSAGE if any(key not in IMPORT_METADATA for key in data) else None
