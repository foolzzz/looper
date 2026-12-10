"""Neutral capability adapter isolating optional browser/desktop wiring from core surfaces.

Core modules import this adapter rather than referencing browser or desktop
subpackages directly, keeping default-off surfaces byte-identical when switches
are off. Do not bind ``Tool`` instances at module scope here.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..action_levels import ActionLevel
from . import ErrorCode, OpError, Tool, check_arguments

logger = logging.getLogger(__name__)
_background_cleanup_tasks: set[asyncio.Task[Any]] = set()
_last_retention_cleanup_monotonic: float = 0.0
_RETENTION_CLEANUP_INTERVAL_SECONDS = 3600.0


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


def all_browser_tool_names() -> frozenset[str]:
    from ..browser import tools as browser_tools

    return browser_tools.ALL_TOOL_NAMES


def is_browser_tool(name: str) -> bool:
    from ..browser import tools as browser_tools

    return name in browser_tools.ALL_TOOL_NAMES


def is_browser_write_tool(name: str) -> bool:
    from ..browser import tools as browser_tools

    return name in browser_tools.WRITE_TOOL_NAMES


def browser_needs_outbound_check(name: str, arguments: Mapping[str, Any]) -> bool:
    """Return True when a ``Risk.READ`` browser navigation tool must pass through ``_outbound_check``."""
    _ = arguments
    return name in ("browser_open", "browser_navigate", "browser_follow_link")


def browser_untrusted_content_from_result(name: str, result: Any) -> str | None:
    """Extract untrusted web text returned by snapshot/extract tools so the turn is marked tainted."""
    if name not in ("browser_snapshot", "browser_extract_text"):
        return None
    if isinstance(result, Mapping) and result.get("ok") is True:
        content = result.get("content")
        if isinstance(content, str) and content:
            return content
    return None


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


async def browser_tool_level_async(name: str, arguments: Mapping[str, Any]) -> ActionLevel:
    """Compute browser ``ActionLevel`` using profile ``allowed_hosts`` when available (RFC §4.6)."""
    from ..browser import audit, policy, tools as browser_tools

    if name in ("browser_open", "browser_navigate"):
        url = arguments.get("url") if isinstance(arguments.get("url"), str) else ""
        if policy.has_query(url):
            return ActionLevel.EXTERNAL
        host = policy.extract_host(url)
        if not host:
            return ActionLevel.EXTERNAL
        try:
            profile = await audit.get_profile()
        except Exception:
            return ActionLevel.EXTERNAL
        if profile is not None and policy.host_matches(host, profile.get("allowed_hosts") or ()):
            return ActionLevel.INSIDE
        return ActionLevel.EXTERNAL
    return browser_tools.tool_action_level(name, arguments)


def runtime_supports_browser_path_deny(runtime_type: str | None) -> bool:
    """Only runtimes that receive and enforce ``permissions.deny`` rules may be granted task browser access."""
    return runtime_type == "claude_code"


def runtime_supports_vision(runtime_type: str | None) -> bool:
    """Return True iff the registered runtime adapter accepts image inputs."""
    if not runtime_type:
        return False
    from ..runtimes import ADAPTERS, ImageInput

    adapter = ADAPTERS.get(runtime_type)
    return adapter is not None and adapter.image_input is not ImageInput.NONE


def browser_profile_deny_paths(runtime_root: Path | None) -> tuple[str, ...]:
    """Return the managed Mode A browser profile directory that task runtimes must never read."""
    if runtime_root is None:
        return ()
    return (str((Path(runtime_root) / "browser" / "profile-a").resolve()),)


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


def schedule_close_browser_session(owner_key: str, *, end_reason: str = "run_ended") -> None:
    """Schedule async cleanup of a browser session from synchronous lifecycle hooks (e.g. ``revoke_run``)."""
    from ..browser import tools as browser_tools

    if browser_tools._runtime_singleton is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(close_browser_session(owner_key, end_reason=end_reason))
    _background_cleanup_tasks.add(task)
    task.add_done_callback(_background_cleanup_tasks.discard)


async def shutdown_browser_runtime() -> None:
    """Close any active managed browser sessions and stop Chromium cleanly on server shutdown."""
    from ..browser import tools as browser_tools

    runtime = browser_tools._runtime_singleton
    if runtime is None:
        return
    try:
        await runtime.close()
    except Exception:
        logger.warning("Failed to close managed browser runtime on shutdown", exc_info=True)
    finally:
        browser_tools.set_runtime(None)


async def cleanup_browser_retention(runtime_root: Path) -> dict[str, int]:
    from ..browser import audit, browser_settings

    return await audit.cleanup_retention(runtime_root, retention_days=browser_settings.retention_days())


async def run_browser_housekeeping_tick(runtime_root: Path) -> None:
    """Periodic Mode A housekeeping: sweep idle sessions and run throttled retention cleanup (no-op while off)."""
    global _last_retention_cleanup_monotonic
    if not browser_v1_enabled():
        return
    from ..browser import tools as browser_tools

    runtime = browser_tools._runtime_singleton
    if runtime is not None:
        try:
            await runtime.sweep_idle_sessions()
        except Exception:
            logger.debug("Browser idle session sweep failed", exc_info=True)
    now = time.monotonic()
    if now - _last_retention_cleanup_monotonic >= _RETENTION_CLEANUP_INTERVAL_SECONDS:
        _last_retention_cleanup_monotonic = now
        try:
            await cleanup_browser_retention(runtime_root)
        except Exception:
            logger.debug("Browser retention cleanup failed", exc_info=True)


async def operator_confirm_browser(
    confirmation_id: str,
    decision: str,
    *,
    expected_args_digest: str | None = None,
    runtime_root: Path | None = None,
) -> dict[str, Any]:
    """Operator-only execution of a pending bound browser confirmation."""
    from ..browser import tools as browser_tools

    runtime = browser_tools.get_runtime(runtime_root)
    return await runtime.operator_confirm(
        confirmation_id,
        decision,
        expected_args_digest=expected_args_digest,
    )


def list_pending_browser_confirmations(*, runtime_root: Path | None = None) -> list[dict[str, Any]]:
    from ..browser import tools as browser_tools

    runtime = browser_tools._runtime_singleton
    if runtime is None:
        return []
    _ = runtime_root
    return runtime.list_pending_confirmations()
