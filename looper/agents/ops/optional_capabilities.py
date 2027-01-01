"""Neutral capability adapter isolating optional browser/desktop wiring from core surfaces.

Core modules import this adapter rather than referencing browser or desktop
subpackages directly, keeping default-off surfaces byte-identical when switches
are off. Do not bind ``Tool`` instances at module scope here.
"""

from __future__ import annotations

import asyncio
import logging
import sys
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


def desktop_v1_enabled() -> bool:
    """Return True only when both ``browser.enabled`` and ``browser.desktop`` are on."""
    from ..browser import browser_settings

    return browser_settings.enabled() and browser_settings.desktop_enabled()


def embedded_browser_v1_enabled() -> bool:
    """Return True only when both ``browser.enabled`` and ``browser.embedded.enabled`` are on."""
    from ..browser import browser_settings

    return browser_settings.enabled() and browser_settings.embedded_enabled()


def browser_annotations_v1_enabled() -> bool:
    """Return True only when both ``browser.enabled`` and ``browser.annotations.enabled`` are on."""
    from ..browser import browser_settings

    return browser_settings.enabled() and browser_settings.annotations_enabled()


def worktree_diff_v1_enabled() -> bool:
    """Return True only when ``workbench.worktree_diff.enabled`` is on (default False)."""
    from .. import worktree_diff

    return worktree_diff.worktree_diff_enabled_sync()


def sse_resume_enabled() -> bool:
    """Return True when ``workbench.sse_resume.enabled`` is on (default True)."""
    from .. import worktree_diff

    return worktree_diff.sse_resume_enabled_sync()


def trace_inspector_enabled() -> bool:
    """Return True when ``workbench.trace_inspector.enabled`` is on (default True)."""
    from ..llmrec import trace_inspector

    return trace_inspector.trace_inspector_enabled_sync()


def trace_mcp_tools_enabled() -> bool:
    """Return True when ``workbench.trace_mcp_tools.enabled`` is on (default False)."""
    from ..llmrec import trace_inspector

    return trace_inspector.trace_mcp_tools_enabled_sync()


def remote_worktree_preview_enabled() -> bool:
    """Return True when ``remote_execution.worktree_preview.enabled`` is on (default False)."""
    from .. import remote_worktree

    return remote_worktree.remote_worktree_preview_enabled_sync()


def v1_state_key() -> tuple[bool, bool, bool, bool, bool, bool, bool, bool, bool]:
    """Cache key for switch-gated v1 operations and OpenAPI document generation."""
    return (
        browser_v1_enabled(),
        desktop_v1_enabled(),
        embedded_browser_v1_enabled(),
        browser_annotations_v1_enabled(),
        worktree_diff_v1_enabled(),
        sse_resume_enabled(),
        trace_inspector_enabled(),
        trace_mcp_tools_enabled(),
        remote_worktree_preview_enabled(),
    )


def browser_settings_view() -> dict[str, Any]:
    from ..browser import browser_settings

    return browser_settings.view()


async def browser_settings_update(changes: Mapping[str, Any]) -> dict[str, Any]:
    from ..browser import browser_settings

    updated = await browser_settings.update(changes)
    if not desktop_v1_enabled():
        await shutdown_desktop_runtime()
    return updated


def all_browser_tool_names() -> frozenset[str]:
    from ..browser import tools as browser_tools

    return browser_tools.ALL_KNOWN_TOOL_NAMES


def is_browser_tool(name: str) -> bool:
    from ..browser import tools as browser_tools

    return name in browser_tools.ALL_KNOWN_TOOL_NAMES


def is_browser_write_tool(name: str) -> bool:
    from ..browser import tools as browser_tools

    return name in (browser_tools.WRITE_TOOL_NAMES | browser_tools.EMBEDDED_WRITE_TOOL_NAMES)


def all_desktop_tool_names() -> frozenset[str]:
    from ..browser.desktop import runtime as desktop_runtime

    return desktop_runtime.DESKTOP_ALL_TOOL_NAMES


def is_desktop_tool(name: str) -> bool:
    if not name.startswith("desktop_"):
        return False
    from ..browser.desktop import runtime as desktop_runtime

    return name in desktop_runtime.DESKTOP_ALL_TOOL_NAMES


def is_desktop_write_tool(name: str) -> bool:
    if not name.startswith("desktop_"):
        return False
    from ..browser.desktop import runtime as desktop_runtime

    return name in desktop_runtime.DESKTOP_WRITE_TOOL_NAMES


def is_desktop_forbidden_tool(name: str) -> bool:
    """Return True for operator-only desktop names (e.g. ``desktop_confirm``) that agents may never call."""
    if not name.startswith("desktop_") or not desktop_v1_enabled():
        return False
    from ..browser.desktop import runtime as desktop_runtime

    return name in desktop_runtime.DESKTOP_FORBIDDEN_TOOL_NAMES


def browser_needs_outbound_check(name: str, arguments: Mapping[str, Any]) -> bool:
    """Return True when a ``Risk.READ`` browser navigation tool must pass through ``_outbound_check``."""
    _ = arguments
    return name in ("browser_open", "browser_navigate", "browser_follow_link")


def browser_untrusted_content_from_result(name: str, result: Any) -> str | None:
    """Extract untrusted web or desktop content returned by read/screenshot tools so the turn is marked tainted."""
    if name in ("browser_snapshot", "browser_extract_text", "browser_console", "browser_network", "browser_verify_page"):
        if isinstance(result, Mapping) and result.get("ok") is True:
            for key in ("content", "fenced_content", "fenced_snapshot"):
                content = result.get(key)
                if isinstance(content, str) and content:
                    return content
        return None
    if name in ("desktop_list_windows", "desktop_snapshot"):
        if isinstance(result, Mapping) and result.get("status") == "ok":
            for key in ("fenced_summary", "fenced_elements", "content"):
                text = result.get(key)
                if isinstance(text, str) and text:
                    return text
        return None
    if name == "desktop_screenshot":
        if isinstance(result, Mapping) and result.get("status") == "ok":
            image_b64 = result.get("image_base64")
            if isinstance(image_b64, str) and image_b64:
                return "[desktop screenshot image]"
        return None
    return None


def redact_tool_arguments(name: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    """Redact sensitive text inputs (such as ``desktop_type`` text or ``browser_fill`` values) before audit/review."""
    if name == "desktop_type" and "text" in arguments:
        return {**arguments, "text": "[redacted]"}
    if name == "browser_fill" and isinstance(arguments.get("fields"), list):
        redacted_fields = [
            {**item, "value": "[redacted]"} if isinstance(item, Mapping) and "value" in item else item
            for item in arguments["fields"]
        ]
        return {**arguments, "fields": redacted_fields}
    return arguments


def untrusted_content_from_result(name: str, result: Any) -> tuple[str, str] | None:
    """Return ``(source_kind, fenced_text)`` when a browser or desktop read returns untrusted content."""
    text = browser_untrusted_content_from_result(name, result)
    if text is None:
        return None
    source = "desktop" if name.startswith("desktop_") else "web"
    return (source, text)


def manager_browser_tools() -> tuple[Tool, ...]:
    """Return the default Manager's operator-only browser tools while ``browser.enabled`` is on."""
    from ..browser import browser_settings, tools as browser_tools

    if not browser_settings.enabled():
        return ()
    return browser_tools.tools_for_role("manager")


def manager_browser_tool(name: str) -> Tool | None:
    from ..browser import tools as browser_tools

    return browser_tools.BY_NAME.get(name)


def manager_desktop_tools() -> tuple[Tool, ...]:
    """Return the default Manager's operator-only Mode C desktop tools while both switches are on."""
    if not desktop_v1_enabled():
        return ()
    from ..browser.desktop import runtime as desktop_runtime

    return desktop_runtime.manager_desktop_tools()


def manager_desktop_tool(name: str) -> Tool | None:
    if not name.startswith("desktop_"):
        return None
    from ..browser.desktop import runtime as desktop_runtime

    return desktop_runtime.manager_desktop_tool(name)


def desktop_tool_level(name: str, arguments: Mapping[str, Any]) -> ActionLevel:
    from ..browser.desktop import runtime as desktop_runtime

    return desktop_runtime.desktop_tool_level(name, arguments)


def manager_desktop_owner_key(manager_id: str, turn: Any) -> str:
    channel = getattr(turn, "channel", None) or "web"
    channel_id = getattr(turn, "channel_id", None) or ""
    chat = getattr(turn, "chat", None) or "default"
    return f"manager:{manager_id}:{channel}:{channel_id}:{chat}"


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
    """Return Mode C desktop tools ONLY for eligible roles while both switches are on."""
    if not desktop_v1_enabled():
        return ()
    if role not in ("manager", "task_manager"):
        return ()
    from ..browser.desktop import runtime as desktop_runtime

    return desktop_runtime.all_desktop_tools()


async def task_desktop_allowed(
    task_id: str,
    *,
    task: Mapping[str, Any] | None = None,
    pool: Any = None,
) -> bool:
    """Return True iff Mode C desktop is on, ``tasks.initiator == 'operator'``, operator is present, and mode is direct."""
    if not desktop_v1_enabled():
        return False
    from ...db import tasks as db_tasks
    from .. import research

    initiator = await db_tasks.get_task_initiator(task_id, pool=pool)
    if initiator != "operator":
        return False
    row = task if task is not None else await db_tasks.get_task(task_id, pool=pool)
    if row is None:
        return False
    if row.get("chat_group") or row.get("client_id") is not None:
        return False
    if research.is_research(row):
        return False
    return db_tasks.interaction_mode(row["status"]) is db_tasks.InteractionMode.DIRECT


async def run_task_desktop_tool(
    *,
    task_id: str,
    owner_key: str,
    task: Mapping[str, Any],
    name: str,
    raw_arguments: Any,
    operator_present: bool = False,
    supports_vision: bool = False,
    runtime_root: Path | None = None,
) -> dict[str, Any]:
    """Validate and execute one Mode C desktop tool call for a direct-mode ``TaskManager``."""
    if not desktop_v1_enabled():
        raise OpError(ErrorCode.FORBIDDEN, "Desktop automation capability is disabled.")
    if not operator_present:
        raise OpError(ErrorCode.FORBIDDEN, "not in a turn Looper sent")
    if not await task_desktop_allowed(task_id, task=task):
        raise OpError(
            ErrorCode.FORBIDDEN,
            "Desktop automation requires an operator-initiated task in direct mode with the operator present.",
        )
    from ..browser.desktop import runtime as desktop_runtime
    from ..browser.desktop.tools import DesktopCaller

    tool = desktop_runtime.manager_desktop_tool(name)
    if tool is None:
        if name in desktop_runtime.DESKTOP_FORBIDDEN_TOOL_NAMES:
            raise OpError(ErrorCode.FORBIDDEN, f"{name} is operator-only and not callable by agents.")
        raise OpError(ErrorCode.INVALID, f"Unknown desktop tool: {name!r}")

    checked = check_arguments(tool.schema, raw_arguments)
    caller = DesktopCaller(
        role="task_manager",
        operator_present=bool(operator_present),
        is_default_manager=False,
        task_mode="direct",
        task_initiator="operator",
        can_view_images=supports_vision,
        channel="web",
        group=bool(task.get("chat_group")),
        client_id=task.get("client_id"),
    )
    runtime = desktop_runtime.get_runtime(runtime_root)
    return await runtime.call(
        owner_key=owner_key,
        caller=caller,
        tool_name=name,
        arguments=checked,
        runtime_root=runtime_root,
    )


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
    allowed_tools = browser_tools.tools_for_role("reviewer" if effective_read_only else role)
    tool = next((item for item in allowed_tools if item.name == name), None)
    if tool is None:
        if name in browser_tools.ALL_KNOWN_TOOL_NAMES:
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


def _loaded_desktop_runtime() -> Any:
    mod = sys.modules.get("looper.agents.browser.desktop.runtime")
    if mod is None:
        return None
    return mod.current_runtime()


async def desktop_end_turn(owner_key: str) -> dict[str, Any] | None:
    runtime = _loaded_desktop_runtime()
    if runtime is None:
        return None
    return await runtime.end_turn(owner_key)


def schedule_desktop_end_turn(owner_key: str) -> None:
    runtime = _loaded_desktop_runtime()
    if runtime is None:
        return
    runtime.schedule_end_turn(owner_key)


async def desktop_revoke_on_background(owner_key: str) -> dict[str, Any] | None:
    runtime = _loaded_desktop_runtime()
    if runtime is None:
        return None
    return await runtime.revoke_on_background(owner_key)


def schedule_desktop_revoke_on_background(owner_key: str) -> None:
    runtime = _loaded_desktop_runtime()
    if runtime is None:
        return
    runtime.schedule_revoke_on_background(owner_key)


async def shutdown_desktop_runtime() -> None:
    """Stop and revoke all active Mode C desktop sessions cleanly on server shutdown."""
    mod = sys.modules.get("looper.agents.browser.desktop.runtime")
    if mod is None:
        return
    runtime = mod.current_runtime()
    if runtime is None:
        return
    try:
        await runtime.close()
    except Exception:
        logger.warning("Failed to close Mode C desktop runtime on shutdown", exc_info=True)
    finally:
        mod.set_runtime(None)


async def shutdown_browser_runtime() -> None:
    """Close any active managed browser and Mode C desktop sessions cleanly on server shutdown."""
    from ..browser import tools as browser_tools

    runtime = browser_tools._runtime_singleton
    if runtime is not None:
        try:
            await runtime.close()
        except Exception:
            logger.warning("Failed to close managed browser runtime on shutdown", exc_info=True)
        finally:
            browser_tools.set_runtime(None)
    await shutdown_desktop_runtime()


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


async def list_pending_desktop(*, runtime_root: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """List pending Mode C grant requests and action confirmations across active desktop sessions."""
    _ = runtime_root
    runtime = _loaded_desktop_runtime()
    if runtime is None:
        return {"grants": [], "confirmations": []}
    return await runtime.list_pending()


async def operator_decide_desktop_grant(
    grant_request_id: str,
    decision: str,
    *,
    runtime_root: Path | None = None,
) -> dict[str, Any]:
    """Operator-only approval or rejection of a pending Mode C app grant request."""
    from .. import mobile_push
    from ..browser.desktop import runtime as desktop_runtime

    runtime = desktop_runtime.get_runtime(runtime_root)
    result = await runtime.decide_grant(grant_request_id, decision)
    mobile_push.schedule_dismiss(grant_request_id, event_kind="desktop_approval")
    return result


async def operator_confirm_desktop(
    confirmation_id: str,
    decision: str,
    *,
    expected_binding_hash: str | None = None,
    runtime_root: Path | None = None,
) -> dict[str, Any]:
    """Operator-only approval or rejection of a pending Mode C bound action confirmation."""
    from .. import mobile_push
    from ..browser.desktop import runtime as desktop_runtime

    runtime = desktop_runtime.get_runtime(runtime_root)
    result = await runtime.confirm_action(
        confirmation_id,
        decision,
        expected_binding_hash=expected_binding_hash,
    )
    mobile_push.schedule_dismiss(confirmation_id, event_kind="desktop_approval")
    return result
