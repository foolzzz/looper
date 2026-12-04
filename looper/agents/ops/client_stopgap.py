"""Changes an API client may not make for now; the operator makes them in the dashboard or the CLI.

A client's write used to go ``needs_confirmation`` and the same client confirmed it. For the changes below that is
not enough, so a client principal's request is refused outright: nothing is created as a pending item and nothing is
applied. A request-and-confirm flow for clients is to follow. Operators are not affected.

``refusal`` is the one decision; every entry point that reaches the same state asks it: the ``/api/v1`` domain and
tool operations (``ClientOps.call``) and the configuration import (``config_imports.authorize``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import ErrorCode, OpError

MESSAGE = "This change needs the operator: use the dashboard, or the CLI with the operator token."

# Operations that are refused whatever they carry (the operation id, or the tool name for a tool operation).
ALWAYS = frozenset({
    "managers.create", "managers.update", "manager_templates.put",
    "tasks.requirement_update",
    "project_knowledge.add", "project_knowledge.update", "project_knowledge.confirm_draft",
    "project_skills.add", "project_skills.update", "project_skills.delete",
    # global role prompts: resetting a role's prompt
    "roles.reset_prompt",
})

# Refused only when the call carries the field (anywhere in its arguments): operation or tool -> fields.
WITH_FIELD: Mapping[str, tuple[str, ...]] = {
    # project background
    "looper_projects": ("background",), "project_admin.create": ("background",), "project_admin.update": ("background",),
    "tasks.create": ("background",),
    # Agent Profile custom prompt
    "looper_agent_profiles": ("custom_prompt",), "profiles.create": ("custom_prompt",),
    "profiles.update": ("custom_prompt",),
    # a task's requirement through its other entry points
    "looper_task_update": ("requirement",), "tasks.configure": ("requirement",),
    # global role prompts
    "roles.update": ("system_prompt",), "agent_settings.update_role": ("harness_prompt",),
}


def _carries(value: Any, field: str) -> bool:
    if isinstance(value, Mapping):
        return field in value or any(_carries(item, field) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_carries(item, field) for item in value)
    return False


def refusal(name: str, arguments: Any) -> str | None:
    """The refusal message for a client's call of ``name``; None when a client may make it."""
    if name in ALWAYS:
        return MESSAGE
    fields = WITH_FIELD.get(name)
    if fields and any(_carries(arguments, field) for field in fields):
        return MESSAGE
    return None


def import_refusal(data: Mapping[str, Any]) -> str | None:
    """The refusal message for a configuration import a client stages that adds project knowledge; None otherwise.
    A project's background and a profile's custom prompt are judged on their resulting value (``imported_project``,
    ``imported_profile``), as the importer reaches them."""
    projects = data.get("projects")
    if isinstance(projects, list):
        for project in projects:
            if isinstance(project, Mapping) and (project.get("knowledge") or project.get("items")):
                return MESSAGE
    return None


def imported_project(client: bool, current: Mapping[str, Any] | None, values: Mapping[str, Any]) -> None:
    """Refuse a client's configuration import whose resulting project background differs from the stored one
    (clearing it included)."""
    if client and (values.get("background") or "") != ((current or {}).get("background") or ""):
        raise OpError(ErrorCode.FORBIDDEN, MESSAGE)


def imported_profile(client: bool, current: Mapping[str, Any] | None, values: Mapping[str, Any]) -> None:
    """Refuse a client's configuration import whose resulting Agent Profile custom prompt differs from the stored
    one (clearing it included)."""
    if client and (values.get("custom_prompt") or "") != ((current or {}).get("custom_prompt") or ""):
        raise OpError(ErrorCode.FORBIDDEN, MESSAGE)


def imported_role(client: bool, current: Mapping[str, Any] | None, values: Mapping[str, Any]) -> None:
    """Refuse a client's configuration import whose resulting global role prompt differs from the stored one
    (a prompt that follows the recommended default counts as unset)."""
    if client and (values.get("prompt") or "") != ((current or {}).get("prompt") or ""):
        raise OpError(ErrorCode.FORBIDDEN, MESSAGE)


def imported_layer(client: bool, current: Mapping[str, Any] | None, values: Mapping[str, Any]) -> None:
    """Refuse a client's configuration import whose resulting harness prompt of a layer differs from the stored one
    (clearing it included)."""
    if client and (values.get("harness_prompt") or "") != ((current or {}).get("harness_prompt") or ""):
        raise OpError(ErrorCode.FORBIDDEN, MESSAGE)
