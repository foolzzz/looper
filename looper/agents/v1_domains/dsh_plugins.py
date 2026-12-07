"""Operator-only registration of local DSH plugins (by copy, into a content-addressed immutable store).

Not a Manager tool and never open to an API client: a plugin's code runs inside the DSH process with the operator's
authority. ``register`` stages the copy and answers ``needs_confirmation`` with the file list, the fingerprint and the
warnings; only the confirmed run launches the copy and records it. The confirmation is the server's: ``run`` refuses a
call that did not come through it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ...db.connection import get_pool
from .. import dsh_plugin_switch, dsh_plugins
from ..api_v1 import Operation, _array, _object, _BOOL
from ..ops import ErrorCode, OpError

_STR = {"type": "string", "minLength": 1}
_ARRAY_STR = _array({"type": "string"})
_VERSION = _object({"fingerprint": {"type": "string"}, "version": {"type": "string"},
                    "tools": _ARRAY_STR, "config_keys": _ARRAY_STR, "engines_dsh": {"type": "string"},
                    "files": {"type": "integer"}, "registered_at": {"type": "number"}}, closed=True)
_PLUGIN = _object({"name": {"type": "string"}, "selected": {"type": ["string", "null"]},
                   "versions": {"type": "array", "items": _VERSION}}, closed=True)
_LISTING = _object({"plugins": {"type": "array", "items": _PLUGIN}, "builtin_allowlist": _ARRAY_STR}, closed=True)
_REGISTERED = _object({"name": {"type": "string"}, "version": _VERSION}, closed=True)
_SELECTED = _object({"name": {"type": "string"}, "selected": {"type": "string"}}, closed=True)
_REMOVED = _object({"name": {"type": "string"}, "removed_versions": {"type": "integer"}}, closed=True)

RESULTS: dict[str, Any] = {}
# Level (outbound-review RFC, section 4): inside. Each operation reads or writes only Looper's own plugin store; the
# plugin is not run by Looper's tools and nothing leaves the machine.
_SWITCH = _object({"enabled": _BOOL}, closed=True)
SWITCH_DESCRIPTION = (
    "Experimental. Local DSH plugins on an Agent Profile are off until this switch is on, and they run only in a "
    "Worker on the DSH sdk entry. 插件工具不受 DSH 沙箱约束，在进程内以操作者身份执行。"
    + dsh_plugins.KEY_WARNING)
OPERATIONS = (
    Operation("dsh_plugins.switch_get", "POST", "/api/v1/dsh_plugins/switch_get",
              "Read the experimental DSH plugins switch.",
              "Read the experimental DSH plugins switch. It is off by default. " + SWITCH_DESCRIPTION,
              _object({}, closed=True), _SWITCH, risk="read", operator_only=True),
    Operation("dsh_plugins.switch_update", "POST", "/api/v1/dsh_plugins/switch_update",
              "Turn the experimental DSH plugins switch on or off.",
              "Turn the experimental DSH plugins switch on or off. A null restores the default (off). " + SWITCH_DESCRIPTION,
              _object({"enabled": {"type": ["boolean", "null"]}}, ["enabled"], closed=True), _SWITCH,
              risk="high", confirms=True, operator_only=True),
    Operation("dsh_plugins.list", "POST", "/api/v1/dsh_plugins/list",
              "List the registered local DSH plugins.",
              "List the registered local DSH plugins. Each shows its versions and the tools it registers; the built-in "
              "plugins an operator may enable are listed too.",
              _object({}, closed=True), _LISTING, risk="read", operator_only=True),
    Operation("dsh_plugins.register", "POST", "/api/v1/dsh_plugins/register",
              "Register a local DSH plugin directory by copy.",
              "Register a local DSH plugin directory by copy. The answer needs confirmation first: it lists the files and "
              "the fingerprint of the installed tree, and the plugin is launched only after the operator confirms.",
              _object({"source": _STR}, closed=True), _REGISTERED, risk="high", confirms=True, operator_only=True),
    Operation("dsh_plugins.select", "POST", "/api/v1/dsh_plugins/select",
              "Select a registered version of a DSH plugin.",
              "Select a registered version of a DSH plugin. New bindings use it; selecting the previous version is the "
              "rollback, and sessions that already run keep the version they started with.",
              _object({"name": _STR, "fingerprint": _STR}, closed=True), _SELECTED, risk="write", operator_only=True),
    Operation("dsh_plugins.unregister", "POST", "/api/v1/dsh_plugins/unregister",
              "Unregister a local DSH plugin and delete its stored versions.",
              "Unregister a local DSH plugin and delete its stored versions. Refused while a Profile references it.",
              _object({"name": _STR}, closed=True), _REMOVED, risk="high", confirms=True, operator_only=True),
)

ProfileReferences = Callable[[str], Awaitable[list[str]]]


async def stored_profile_references(name: str) -> list[str]:
    """The Profiles whose engine options load ``name``."""
    from ...db import profile_registry as db

    return await db.profiles_loading_plugin(name)


profile_references: ProfileReferences = stored_profile_references
engine_factory: Callable[[], dsh_plugins.Engine] = dsh_plugins.DshEngine
installer: dsh_plugins.Runner = dsh_plugins.run_process


async def known_work_dirs() -> list[str]:
    """Every directory a task, schedule, project or step may work in: a plugin source may not be inside any of them."""
    pool = get_pool()
    rows = await pool.fetch(
        "SELECT work_dir AS path FROM projects UNION SELECT unnest(workspace_links) FROM projects "
        "UNION SELECT work_dir FROM tasks UNION SELECT work_dir FROM schedules "
        "UNION SELECT work_dir FROM manager_task_templates UNION SELECT path FROM step_workspaces "
        "UNION SELECT repo_dir FROM step_workspaces")
    return sorted({row["path"] for row in rows if row["path"]})


_CODES = {"fingerprint_mismatch": ErrorCode.CONFLICT, "referenced": ErrorCode.CONFLICT,
          "already_registered": ErrorCode.CONFLICT, "not_found": ErrorCode.NOT_FOUND,
          "dsh_unavailable": ErrorCode.UNAVAILABLE, "pnpm_unavailable": ErrorCode.UNAVAILABLE,
          "registry_unreadable": ErrorCode.UNAVAILABLE}


def refusal(error: dsh_plugins.PluginError) -> OpError:
    """The typed answer for a registration refusal: its stable code in ``details.reason``."""
    return OpError(_CODES.get(error.code, ErrorCode.INVALID), str(error), details={"reason": error.code})  # type: ignore[typeddict-item]


def _root(server: Any) -> Path:
    root = getattr(server, "_runtime_root", None)
    if root is None:
        raise OpError(ErrorCode.UNAVAILABLE, "the server has no runtime root")
    return Path(root)


async def _blocking(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return await asyncio.to_thread(function, *args, **kwargs)
    except dsh_plugins.PluginError as error:
        raise refusal(error) from None


async def impact(server, operation, arguments, principal, headers, confirmation: dict[str, Any] | None = None):
    if operation.operation_id == "dsh_plugins.switch_update":
        value = arguments["enabled"]
        state = "off" if value is None else ("on" if value else "off")
        return (f"把实验开关「Agent Profile 的 DSH 插件」设为{'开' if state == 'on' else '关'}。"
                f"{dsh_plugins.SANDBOX_WARNING}{dsh_plugins.KEY_WARNING}"
                "开关只影响之后的保存和启动；已保存的 Profile 不变。")
    if operation.operation_id not in ("dsh_plugins.register", "dsh_plugins.unregister"):
        return None  # reads and selecting a version are not confirmed
    root = _root(server)
    if operation.operation_id == "dsh_plugins.unregister":
        name = arguments["name"]
        entry = await _blocking(dsh_plugins.Registry(root).get, name)
        users = await profile_references(name)
        if users:
            raise refusal(dsh_plugins.PluginError("referenced", f"{name} is used by Profiles: {', '.join(users)}"))
        return (f"删除已登记的插件 {name}：{len(entry['versions'])} 个版本的存储目录会被删除。"
                "正在运行的会话如果还在用某个版本，需要先结束。")
    await asyncio.to_thread(dsh_plugins.sweep_staging, root)
    staged = await _blocking(dsh_plugins.stage, Path(arguments["source"]), runtime_root=root,
                             work_dirs=await known_work_dirs(), engine=engine_factory(), runner=installer)
    if confirmation is not None:
        confirmation["staged"] = staged
    return dsh_plugins.confirmation_text(staged)


async def run(server, operation, arguments, principal, headers, confirmation: dict[str, Any] | None = None):
    if operation.operation_id == "dsh_plugins.switch_get":
        return await dsh_plugin_switch.view()
    if operation.operation_id == "dsh_plugins.switch_update":
        return await dsh_plugin_switch.update(arguments["enabled"])
    root = _root(server)
    registry = dsh_plugins.Registry(root)
    match operation.operation_id:
        case "dsh_plugins.list":
            return {"plugins": await _blocking(registry.list), "builtin_allowlist": sorted(dsh_plugins.BUILTIN_ALLOWLIST)}
        case "dsh_plugins.register":
            staged = (confirmation or {}).get("staged")
            if not isinstance(staged, dsh_plugins.Staged):
                raise OpError(ErrorCode.INVALID, "registration runs only after its confirmation")
            version = await _blocking(dsh_plugins.commit, staged, runtime_root=root, engine=engine_factory(),
                                      expected=staged.fingerprint)
            await _blocking(registry.add, staged.manifest.name, version)
            return {"name": staged.manifest.name, "version": version.to_dict()}
        case "dsh_plugins.select":
            await _blocking(registry.select, arguments["name"], arguments["fingerprint"])
            return {"name": arguments["name"], "selected": arguments["fingerprint"]}
        case _:
            name = arguments["name"]
            removed = await _blocking(registry.remove, name, await profile_references(name))
            return {"name": name, "removed_versions": len(removed)}

