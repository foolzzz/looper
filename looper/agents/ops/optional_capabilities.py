"""Neutral capability adapter isolating optional browser/desktop wiring from core surfaces.

Core modules import this adapter rather than referencing browser or desktop
subpackages directly, keeping default-off surfaces byte-identical when switches
are off. Do not bind ``Tool`` instances at module scope here.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..action_levels import ActionLevel
from . import ErrorCode, OpError, Tool, check_arguments


def browser_v1_enabled() -> bool:
    """Return True only when the master ``browser.enabled`` switch is on."""
    from ..browser import browser_settings

    return browser_settings.enabled()


def v1_state_key() -> tuple[bool]:
    """Cache key for switch-gated v1 operations and OpenAPI document generation."""
    return (browser_v1_enabled(),)


def browser_settings_view() -> dict[str, Any]:
    from ..browser import browser_settings

    return browser_settings.view()


async def browser_settings_update(changes: Mapping[str, Any]) -> dict[str, Any]:
    from ..browser import browser_settings

    return await browser_settings.update(changes)


def is_browser_tool(name: str) -> bool:
    from ..browser import tools as browser_tools

    return name in browser_tools.ALL_TOOL_NAMES


def manager_browser_tools() -> tuple[Tool, ...]:
    """Return the default Manager's operator-only browser tools while ``browser.enabled`` is on."""
    from ..browser import browser_settings, tools as browser_tools

    if not browser_settings.enabled():
        return ()
    return browser_tools.ALL_TOOLS


def manager_browser_tool(name: str) -> Tool | None:
    from ..browser import tools as browser_tools

    return browser_tools.BY_NAME.get(name)


def browser_tool_level(name: str, arguments: Mapping[str, Any]) -> ActionLevel:
    from ..browser import tools as browser_tools

    return browser_tools.tool_action_level(name, arguments)


def desktop_tools_for(role: str) -> tuple[Tool, ...]:
    """Extension hook for Mode C desktop tools (returns empty tuple when disabled)."""
    _ = role
    return ()


async def task_browser_allowed(task_id: str, *, pool: Any = None) -> bool:
    """Return True iff ``browser.enabled`` is on, ``project.browser`` is True, and ``tasks.initiator == 'operator'``."""
    from ..browser import browser_settings

    if not browser_settings.enabled():
        return False
    from ...db import projects as db_projects, tasks as db_tasks

    initiator = await db_tasks.get_task_initiator(task_id, pool=pool)
    if initiator != "operator":
        return False
    project = await db_projects.get_task_project(task_id, pool=pool)
    return bool(project and project.get("browser") is True)


def task_browser_tools_for(role: str) -> tuple[Tool, ...]:
    """Return the browser tool catalog for a task role (read-only for planner/reviewer)."""
    from ..browser import tools as browser_tools

    return browser_tools.tools_for_role(role)


async def run_task_browser_tool(
    *,
    task_id: str,
    owner_key: str,
    role: str,
    name: str,
    raw_arguments: Any,
    read_only: bool = False,
    supports_vision: bool = False,
    runtime_root: Path | None = None,
) -> dict[str, Any]:
    """Validate and run one browser tool call for a task agent (TaskManager, Planner, Worker, Reviewer)."""
    from ..browser import browser_settings, sessions, tools as browser_tools

    if not browser_settings.enabled():
        raise OpError(ErrorCode.FORBIDDEN, "Managed browser capability is disabled.")
    if not await task_browser_allowed(task_id):
        raise OpError(
            ErrorCode.FORBIDDEN,
            "Managed browser access requires an operator-initiated task in a project with browser enabled.",
        )

    effective_read_only = read_only or role in ("planner", "reviewer")
    allowed_tools = browser_tools.READ_ONLY_TOOLS if effective_read_only else browser_tools.ALL_TOOLS
    tool = next((item for item in allowed_tools if item.name == name), None)
    if tool is None:
        if name in browser_tools.ALL_TOOL_NAMES:
            raise OpError(
                ErrorCode.FORBIDDEN,
                f"{name} is a write browser tool and is not available to {role} (read-only browser access).",
            )
        raise OpError(ErrorCode.INVALID, f"Unknown browser tool: {name!r}")

    checked = check_arguments(tool.schema, raw_arguments)
    initiator = role if role in ("worker", "planner", "reviewer") else "manager_turn"
    caller = sessions.BrowserCaller(
        owner_key=owner_key,
        initiator=initiator,
        task_id=task_id,
        read_only=effective_read_only,
        supports_vision=supports_vision,
    )
    runtime = browser_tools.get_runtime(runtime_root)
    return await runtime.call(caller, name, checked)


async def close_browser_session(owner_key: str, *, end_reason: str = "run_ended") -> None:
    from ..browser import tools as browser_tools

    if browser_tools._runtime_singleton is not None:
        await browser_tools._runtime_singleton.close_session_for(owner_key, end_reason=end_reason)


async def cleanup_browser_retention(runtime_root: Path) -> dict[str, int]:
    from ..browser import audit, browser_settings

    return await audit.cleanup_retention(runtime_root, retention_days=browser_settings.retention_days())
