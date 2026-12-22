"""The Manager's T2 tools (Manager tools RFC, section 7): projects, Agent Profiles, LLM accounts and models, the capability
catalog and spending; its settings tool is ``ops.settings``. And T3's configuration export (section 7.1): the
portable configuration file, never with secrets, into the runtime directory.

Each tool calls the code the dashboard's API calls (``projects``,
``profile_registry``, ``catalog``, ``db.llm_records``), so both check alike
and a refusal carries the dashboard's own message (``answered``). Listing and
reading are ``read``; a change is ``write``; deleting a project or an Agent
Profile is ``high``, asked first with code's words, and so is changing a project's background or a profile's custom
prompt in a turn that holds outside content (``prompt_fields``). A provider is registered
without its API key: no tool takes a key (``check_arguments``), and the user
enters it on the dashboard.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from ...db import llm_records as db_llm_records, projects as db_projects, managers as db_managers
from .. import catalog, profile_registry, projects
from ..agent_settings import SettingsError, SettingsNotFound
from ..model_names import MODEL_NAME_SCHEMA
from ..run_usage import CostStatus
from ..project_execution import ADVISOR_FIELDS, SUBAGENT_FIELDS
from ..projects import HTTP_400, RequestError, project_name
from ..llmrec.dialects import ChatDialect
from ..runtimes import ApiProtocol, AuthKind, VendorType
from ..tiers.journal import clip
from . import API_CHANNEL, Call, ErrorCode, OpError, Risk, Tool, check_arguments, prompt_fields
from .tasks import _TASK_ID, _request_error, _task, _task_argument

T = TypeVar("T")

# How many of a project's tasks looper_costs lists, most first.
COST_TASKS_LISTED = 10
KEY_NOTE = ("Looper stores no API key from chat: ask the user to enter the provider's key on the dashboard (Settings → "
            "LLM Providers → {name} → API key); its Agent Profiles cannot run until then.")


async def answered(request: Awaitable[T]) -> T:
    """``request``'s result; a refusal of the dashboard's code as the tool's error, with its message and the code
    its HTTP status stands for."""
    try:
        return await request
    except RequestError as exc:
        raise _request_error(exc) from None
    except (profile_registry.RegistryNotFound, catalog.CatalogNotFound, SettingsNotFound) as exc:
        raise OpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except (profile_registry.RegistryConflict, catalog.CatalogConflict) as exc:
        raise OpError(ErrorCode.CONFLICT, str(exc)) from None
    except profile_registry.RegistryError as exc:
        raise OpError(ErrorCode.INVALID, str(exc), field=exc.field) from None
    except (catalog.CatalogError, SettingsError) as exc:
        raise OpError(ErrorCode.INVALID, str(exc), details=getattr(exc, "details", None)) from None


async def project_named(raw: Any, *, manager_id: str | None = None,
                        project_ids: Sequence[str] | None = None) -> dict[str, Any]:
    """The project of that name (ignoring case), with its counts; refuses an unknown one."""
    try:
        name = project_name(raw)
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, f"project: {exc}") from None
    row = await db_projects.find_project_by_name(name)
    project = await db_projects.get_project(row["id"], manager_id=manager_id) \
        if row is not None and (project_ids is None or row["id"] in project_ids) else None
    if project is None:
        raise OpError(ErrorCode.NOT_FOUND, f"no project named {name!r}; the Projects line before the message lists "
                                           "them")
    return project


def by_id_or_name(rows: Iterable[Mapping[str, Any]], wanted: Any, *, id_key: str, what: str,
                  keys: tuple[str, ...] = ("name",)) -> dict[str, Any]:
    """The row whose ``id_key`` is ``wanted``, else whose ``keys`` value is (ignoring case); refuses none, naming
    the rows there are."""
    rows = list(rows)
    text = str(wanted or "").strip()
    match = next((r for r in rows if r[id_key] == text), None) or next(
        (r for r in rows for key in keys if str(r.get(key) or "").casefold() == text.casefold()), None)
    if match is None:
        names = ", ".join(str(r[keys[0]]) for r in rows[:30])
        raise OpError(ErrorCode.NOT_FOUND, f"no {what} {text!r}; there are: {names or 'none'}")
    return dict(match)


def _required(arguments: Mapping[str, Any], action: str, *names: str) -> None:
    missing = [name for name in names if arguments.get(name) is None]
    if missing:
        raise OpError(ErrorCode.INVALID, f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} required for "
                                         f"action {action}")


def _given(arguments: Mapping[str, Any], names: Iterable[str], *, clears: Iterable[str] = ()) -> dict[str, Any]:
    """The arguments of ``names`` the call gives; a null one only of ``clears``, where null clears it."""
    clears = set(clears)
    return {name: arguments[name] for name in names
            if name in arguments and (arguments[name] is not None or name in clears)}


# --- looper_projects ---


def project_tool(tool: Tool) -> Tool:
    """Describe the configured default directory without changing the unconfigured tool."""
    if tool.name != "looper_projects" or not (root := projects.projects_root()):
        return tool
    work_dir = {**tool.schema["properties"]["work_dir"], "description": (
        f"Its default absolute directory; on create, omit it or use '' for {Path(root) / '<name>'} "
        "(a safe name, with a suffix on collision; an existing directory there is used as is); "
        "do not ask the user for a directory. "
        "On update, '' clears the default.")}
    return replace(tool, schema={**tool.schema, "properties": {**tool.schema["properties"], "work_dir": work_dir}},
        description=tool.description.replace(
        "create (name, and the work_dir and background the user gave; never pick a directory)",
        f"create (name and optional work_dir and background; without work_dir, Looper creates {Path(root) / '<name>'} "
        "using a safe directory name, adding a suffix on a collision; an existing directory there is used as is; "
        "do not ask the user for a directory)"))


def _project_listed(view: Mapping[str, Any]) -> dict[str, Any]:
    return {"project": view["name"], "work_dir": view["work_dir"] or None, "tasks": view["task_count"],
            "active_tasks": view["active_count"], "schedules": view["schedule_count"],
            "background": clip(view["background"], 200) or None,
            "dependency_conditions": view["dependency_conditions"]}


def _model_project(view: Mapping[str, Any]) -> dict[str, Any]:
    """A project as the Manager's tool gives it: without the advisor's settings while its switch is off, so the
    model sees what it saw before the advisor (the advisor RFC, section 13)."""
    hidden = {"memory_lessons"}
    if view.get("advisor") != "on":
        hidden.update(ADVISOR_FIELDS)
    if view.get("subagents") != "on":
        hidden.update(SUBAGENT_FIELDS)
    return {key: value for key, value in view.items() if key not in hidden}


async def _projects(call: Call) -> dict[str, Any]:
    answer = await _project_action(call)
    if isinstance(answer.get("project"), Mapping):
        return {**answer, "project": _model_project(answer["project"])}
    return answer


async def _project_action(call: Call) -> dict[str, Any]:
    arguments, action = call.arguments, call.arguments["action"]
    f = call.scope.tasks
    if action == "list":
        listed = await projects.list_projects(manager_id=f.manager_id, project_ids=f.project_ids)
        return {"projects": [_project_listed(p) for p in listed["projects"]],
                **({"projects_root": listed["projects_root"]} if listed["projects_root"] else {})}
    if action in ("create", "update") and "default_manager_id" in arguments:
        if call.turn.channel != API_CHANNEL and (call.scoped or f.project_ids is not None):
            raise OpError(
                ErrorCode.FORBIDDEN,
                "this Manager cannot change a project's default_manager_id; use the general Manager or the dashboard",
            )
    if action == "create":
        _required(arguments, action, "name")
        fields = {"name": arguments["name"], **_given(arguments, ("work_dir", "background", "default_manager_id"))}
        return {"project": await answered(projects.create_project(fields))}
    _required(arguments, action, "project")
    if call.confirmation.get("project_id"):
        project = await db_projects.get_project(call.confirmation["project_id"],
                                                manager_id=call.manager_id if call.scoped else None)
        if project is None:
            raise OpError(ErrorCode.NOT_FOUND, "the project no longer exists")
    else:
        project = await project_named(arguments["project"], manager_id=f.manager_id, project_ids=f.project_ids)
    if action == "get":
        return {"project": projects.project_view(project)}
    if action == "update":
        fields = _given(arguments, ("name", "work_dir", "background", "dependency_conditions", "default_manager_id"),
                        clears=("dependency_conditions", "default_manager_id"))
        return {"project": await answered(projects.update_project(
            project["id"], fields, manager_id=call.manager_id if call.scoped else None,
            expected_directory_version=call.confirmation.get("directory_version")))}
    if action == "move":
        return await answered(projects.move_project_dir(
            project["id"], _given(arguments, ("to", "link_old")),
            manager_id=call.manager_id if call.scoped else None,
            expected_move_version=call.confirmation.get("move_version")))
    await answered(projects.delete_project(
        project["id"], call.platform.bus, call.manager_address, call.platform.runtime_root,
        manager_id=call.manager_id if call.scoped else None, task_router=call.platform.task_router))
    return {"deleted": project["name"]}


async def _unused(call: Call, project: Mapping[str, Any]) -> dict[str, Any]:
    """Check template and scope before confirmation, without exposing other Managers' counts."""
    return await answered(projects.deletable_project(
        project["id"], manager_id=call.manager_id if call.scoped else None))


async def _deleting_project(call: Call) -> str | None:
    """What deleting a project does, for the user to confirm; None for the other actions."""
    if call.arguments["action"] != "delete":
        return None
    _required(call.arguments, "delete", "project")
    named = await project_named(call.arguments["project"], manager_id=call.manager_id if call.scoped else None)
    project = await _unused(call, named)
    clauses = []
    if count := project.get("schedule_count", 0):
        clauses.append(f"删除它的 {count} 个定时任务（含运行记录）")
    if count := project.get("active_count", 0):
        clauses.append(f"停止它正在运行的 {count} 个任务")
    if count := project.get("task_count", 0):
        clauses.append(("再" if clauses else "")
                       + f"删除它的全部 {count} 个任务（步骤工作区、任务目录、会话和记录；结果分支保留）")
    effects = "它没有任务和定时任务。" if not clauses else "会先" + "，".join(clauses) + "。"
    scoped_managers = await db_managers.managers_scoped_to(project["id"])
    scope_note = ""
    if scoped_managers:
        names = "管家" + "、".join(f"「{m['name']}」" for m in scoped_managers)
        scope_note = (f"它在{names}的项目范围里：删除后会从它们的范围里去掉；范围变空的管家看不到也建不了任务，"
                      "要在设置 → 管家里重新选择项目。")
    return (f"要删除项目「{project['name']}」（默认目录：{project['work_dir'] or '没有'}）吗？{effects}它的 "
            "Agent 设置、规划者可选的 Agent Profile 列表、技能和 MCP 的安装、项目知识和它自己写的技能会一起删除，不能恢复；"
            "目录里的文件不受影响。" + scope_note)


_PROJECT_FIELD_WORDS = {"name": "名称", "description": "描述", "background": "背景"}


def directory_change_impact(project: Mapping[str, Any], change: projects.DirectoryChange,
                            given: Mapping[str, Any]) -> str:
    """What changing a project's directory does to the command schedules that run in it, for the user to confirm
    (the Manager's tool and ``project_admin.update`` alike)."""
    from .schedules import _shown  # ops.schedules imports this module

    old, new = change.old or "没有", change.new or "没有"
    others = [_PROJECT_FIELD_WORDS.get(key, key) for key in sorted(given) if key not in ("action", "project", "work_dir")]
    lines = [f"要修改项目「{project['name']}」的默认目录吗？", f"- 默认目录：{old} → {new}"]
    if others:
        lines.append(f"- 同时修改：{'、'.join(others)}")
    lines.append(f"它的 {len(change.schedules)} 个命令定时任务没有自己的目录，在项目的默认目录里运行；"
                 + ("修改后，它们之后的运行都在新目录里执行（不经过 agent，不花模型额度）：" if change.new
                    else "修改后它们没有目录可用，之后的运行都会失败："))
    for row in change.schedules:
        state = "已启用" if row["enabled"] else "已停用，有一次排队中的运行"
        lines += [f"定时任务「{row['name']}」（{state}）：", f"- 命令：{_shown('command', row, {})}",
                  f"- 目录：{old} → {new}"]
    return "\n".join(lines)


async def _project_name(raw: Any) -> str:
    """A new project's name as the write checks it; its refusal is the write's."""
    try:
        return project_name(raw)
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None


async def _profile_name(raw: Any) -> str:
    """A new Agent Profile's name as the write checks it; its refusal is the write's."""
    return profile_registry.entry_name(raw, profile_registry.PROFILE_NAME_LABEL)


async def _changing_background(call: Call) -> str | None:
    """What a project's new background changes, for the user to confirm in a turn that holds outside content; None
    otherwise, and for a text the call itself refuses."""
    arguments = call.arguments
    if not call.outside or arguments.get("background") is None:
        return None
    try:
        new = projects.project_background(arguments["background"])
    except ValueError:
        return None
    if arguments["action"] == "create":
        _required(arguments, "create", "name")
        # The write's own rule, before the page (or any pattern over the name) sees it.
        name = await answered(_project_name(arguments["name"]))
        project, old = None, ""
    else:
        _required(arguments, "update", "project")
        f = call.scope.tasks
        project = await project_named(arguments["project"], manager_id=f.manager_id, project_ids=f.project_ids)
        old, name = project["background"], project["name"]
    if new == old:
        return None
    if project is not None:
        call.confirmation["project_id"] = project["id"]
    call.confirmation[prompt_fields.QUOTES] = True
    target = f"{'项目' if project else '新项目'}「{name}」"
    return await prompt_fields.confirmation([prompt_fields.Change("背景", target, old, new)], call.outside,
                                            also=arguments.keys() - {"action", "project", "background"})


async def _confirming_project(call: Call) -> str | None:
    """What deleting a project does, changing the directory that enabled or queued command schedules run in, or
    changing its background after outside content; None for the other calls (their own tier)."""
    action = call.arguments["action"]
    if action == "delete":
        return await _deleting_project(call)
    if action == "move":
        _required(call.arguments, "move", "project")
        project = await project_named(call.arguments["project"], manager_id=call.manager_id if call.scoped else None)
        if call.scoped and await db_projects.used_outside_manager(project["id"], call.manager_id):
            raise OpError(ErrorCode.CONFLICT, f"project {project['name']!r} is also used outside this Manager: "
                                              "its directory cannot be moved from here")
        move = await answered(projects.preview_project_move(project, _given(call.arguments, ("to", "link_old"))))
        call.confirmation.update(project_id=project["id"], move_version=move.version)
        return projects.project_move_impact(project, move)
    if action not in ("create", "update"):
        return None
    background = await _changing_background(call)
    if action == "create" or call.arguments.get("work_dir") is None:
        return background
    _required(call.arguments, "update", "project")
    project = await project_named(call.arguments["project"], manager_id=call.manager_id if call.scoped else None)
    change = await answered(projects.directory_change(project, call.arguments["work_dir"]))
    if call.scoped and any(row["manager_id"] != call.manager_id for row in change.schedules):
        raise OpError(ErrorCode.CONFLICT, f"project {project['name']!r}'s directory is also where command "
                                          "schedules outside this Manager run: it cannot be changed from here")
    # Bind empty previews too: a command schedule can be enabled before execution takes the lock.
    call.confirmation.update(project_id=project["id"], directory_version=change.version)
    if not change.schedules:
        return background
    # The quoted texts first: nothing a command or a path holds comes before them.
    return "\n".join(part for part in (background, directory_change_impact(project, change, call.arguments)) if part)


# --- looper_agent_profiles and looper_providers ---


def _tool_roles(roles: Iterable[str]) -> list[str]:
    """The roles with tools among ``roles``: the processor and its ``no_tools`` capability are configured on the
    dashboard, so this tool lists what it did before them."""
    from ..runtimes import TOOL_ROLES

    return [role for role in roles if role in TOOL_ROLES]


def _type_listed(view: Mapping[str, Any]) -> dict[str, Any]:
    """A runtime type as this tool lists it: without the processor among its roles or ``no_tools`` among its
    capabilities (``_tool_roles``)."""
    from ..runtimes import Capability

    return {**view, "roles": _tool_roles(view["roles"]),
            "capabilities": [c for c in view["capabilities"] if c != Capability.NO_TOOLS.value]}


UNREADABLE_MARKER = "the stored engine options cannot be read"


def _engine_options_listed(view: Mapping[str, Any]) -> dict[str, Any]:
    """The ``engine_options`` key of a listed profile: present only when the profile loads plugins or its stored
    value is unreadable (a fixed marker, never the stored text), so a profile without plugins lists exactly as
    before."""
    options = view.get("engine_options") or {}
    if options.get("dsh_plugins"):
        return {"engine_options": {"dsh_plugins": options["dsh_plugins"]}}
    if options.get("unreadable"):
        return {"engine_options": {"dsh_plugins": [], "unreadable": UNREADABLE_MARKER}}
    return {}


def _profile_listed(view: Mapping[str, Any], profiles: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    from ..runtimes import TOOL_ROLES

    used_by = view["used_by"]
    used = profile_registry.usage_text({**used_by, "layers": [
        layer for layer in used_by["layers"] if layer["role"] is None or layer["role"] in TOOL_ROLES]})
    fallback_id = view.get("fallback_profile_id")
    return {"profile_id": view["profile_id"], "name": view["name"], "runtime": view["runtime_name"],
            "provider": view["provider"], "model_id": view["model_id"], "model": view["model"],
            "effort": view["effort"], "model_path": view["model_path"],
            "agent_teams": view["agent_teams"], "web_search": view.get("web_search", True),
            "custom_prompt": view.get("custom_prompt", ""),
            "fallback_profile_id": fallback_id,
            "fallback_profile_name": next((p["name"] for p in profiles if p["profile_id"] == fallback_id), None),
            "roles": _tool_roles(view["roles"]), "builtin": view["builtin"],
            "used_by": used or None, **_engine_options_listed(view)}


def _provider_listed(view: Mapping[str, Any]) -> dict[str, Any]:
    listed = {key: view[key] for key in ("provider_id", "name", "vendor_type", "auth", "endpoints",
                                       "model_count", "profile_count", "builtin", "enabled", "login")}
    listed["max_concurrency"] = view.get("max_concurrency")
    if view["auth"] == "api_key":
        listed["api_key"] = "set" if view["api_key"] else "missing: the user enters it on the dashboard"
    return listed


async def _registry(call: Call | None = None, *, include_logins: bool = True) -> dict[str, Any]:
    manager_id = call.manager_id if call and call.scoped else None
    if not include_logins and profile_registry.registry_view is profile_registry._DEFAULT_REGISTRY_VIEW:
        return await profile_registry._registry_view(manager_id=manager_id, include_logins=False)
    return await profile_registry.registry_view(manager_id=manager_id)


async def _unshared(call: Call, request: Awaitable[T], profile: Mapping[str, Any]) -> T:
    """``request``, a deletion checked against every reference; a scoped Manager is refused without learning of
    anyone else's: only its own usage is spelled out."""
    try:
        return await answered(request)
    except OpError as exc:
        if exc.code is not ErrorCode.CONFLICT or not call.scoped:
            raise
        own = profile_registry.usage_text(profile["used_by"])
        raise OpError(ErrorCode.CONFLICT,
                      f"Agent Profile {profile['name']!r} is still selected" + (f" by {own} and" if own else "")
                      + " elsewhere, outside this Manager: select another profile there first") from None


def _profile(registry: Mapping[str, Any], wanted: Any) -> dict[str, Any]:
    return by_id_or_name(registry["profiles"], wanted, id_key="profile_id", what="Agent Profile")


async def _profile_parts(registry: Mapping[str, Any], arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve a runtime and an exact model reference to their registry ids."""
    parts = {}
    if arguments.get("runtime") is not None:
        parts["runtime_id"] = by_id_or_name(registry["runtimes"], arguments["runtime"], id_key="runtime_id",
                                            what="runtime", keys=("name", "type"))["runtime_id"]
    if arguments.get("model") is not None:
        parts["model_id"] = (await _model_reference(arguments["model"]))["model_id"]
    return parts


def _profile_answer(answer: Mapping[str, Any], registry: Mapping[str, Any]) -> dict[str, Any]:
    return {"profile": _profile_listed(answer["profile"], registry["profiles"]), "warnings": answer["warnings"]}


async def _profiles(call: Call) -> dict[str, Any]:
    arguments, action = call.arguments, call.arguments["action"]
    registry = await _registry(call, include_logins=(action != "list"))
    if action == "list":
        return {"profiles": [_profile_listed(p, registry["profiles"]) for p in registry["profiles"]],
                "runtimes": [{"runtime_id": r["runtime_id"], "name": r["name"], "type": r["type"],
                              "roles": _tool_roles(r["roles"])} for r in registry["runtimes"]],
                "runtime_types": [_type_listed(t) for t in registry["runtime_types"]],
                "models": [{key: m[key] for key in ("model_id", "provider_id", "provider_name", "name", "protocol")}
                           for m in registry["models"]]}
    if action == "create":
        _required(arguments, action, "name", "runtime", "model")
    else:
        _required(arguments, action, "profile")
        profile = _profile(registry, call.confirmation.get("profile_id") or arguments["profile"])
    if action in ("create", "update"):
        from ..acp_guards import AcpSelectionError, refuse_type

        try:
            if action == "update":
                refuse_type(profile["runtime_type"], "looper_agent_profiles")
            if arguments.get("runtime"):
                runtime = by_id_or_name(registry["runtimes"], arguments["runtime"], id_key="runtime_id",
                                        what="runtime", keys=("name", "type"))
                refuse_type(runtime["type"], "looper_agent_profiles")
        except AcpSelectionError as exc:
            raise OpError(ErrorCode.FORBIDDEN, str(exc)) from None
        fields = {**_given(arguments, ("name", "effort", "agent_teams", "web_search", "custom_prompt", "fallback_profile_id"),
                          clears=("effort", "fallback_profile_id")),
                  **await _profile_parts(registry, arguments)}
        manager_id = call.manager_id if call.scoped else None
        if action == "create":
            saved = await answered(profile_registry.create_profile(fields, manager_id=manager_id))
        else:
            saved = await answered(profile_registry.update_profile(profile["profile_id"], fields,
                                                                   manager_id=manager_id))
        answer = _profile_answer(saved, registry)
        from ..fallback_policy import save_notices

        if notices := await save_notices(saved["profile"]["profile_id"]):
            answer["fallback_notices"] = notices
        return answer
    await _unshared(call, profile_registry.delete_profile(profile["profile_id"]), profile)
    return {"deleted": profile["name"]}


async def _changing_custom_prompt(call: Call) -> str | None:
    """What a profile's new custom prompt changes, for the user to confirm in a turn that holds outside content;
    None otherwise, and for a text the call itself refuses."""
    arguments = call.arguments
    if not call.outside or arguments.get("custom_prompt") is None:
        return None
    try:
        new = profile_registry._custom_prompt(arguments["custom_prompt"])
    except profile_registry.RegistryError:
        return None
    if arguments["action"] == "create":
        _required(arguments, "create", "name")
        name = await answered(_profile_name(arguments["name"]))
        profile, old = None, ""
    else:
        _required(arguments, "update", "profile")
        profile = _profile(await _registry(call), arguments["profile"])
        old, name = profile.get("custom_prompt", ""), profile["name"]
    if new == old:
        return None
    if profile is not None:
        call.confirmation["profile_id"] = profile["profile_id"]
    call.confirmation[prompt_fields.QUOTES] = True
    target = f"{'Agent Profile' if profile else '新 Agent Profile'}「{name}」"
    return await prompt_fields.confirmation([prompt_fields.Change("custom_prompt", target, old, new)], call.outside,
                                            also=arguments.keys() - {"action", "profile", "custom_prompt"})


async def _confirming_profile(call: Call) -> str | None:
    """What deleting an Agent Profile does, or changing its custom prompt after outside content, for the user to
    confirm; None for the other calls."""
    if call.arguments["action"] in ("create", "update"):
        if call.arguments["action"] == "update" and call.turn.client_id:
            from ..acp_guards import AcpSelectionError, refuse_type

            _required(call.arguments, "update", "profile")
            profile = _profile(await _registry(call), call.arguments["profile"])
            try:
                refuse_type(profile["runtime_type"], "looper_agent_profiles")
            except AcpSelectionError as exc:
                raise OpError(ErrorCode.FORBIDDEN, str(exc)) from None
        return await _changing_custom_prompt(call)
    if call.arguments["action"] != "delete":
        return None
    _required(call.arguments, "delete", "profile")
    profile = _profile(await _registry(call), call.arguments["profile"])
    row = await _unshared(call, profile_registry.deletable_profile(profile["profile_id"]), profile)
    return profile_deletion_impact(row)


def profile_deletion_impact(row: Mapping[str, Any]) -> str:
    """The same deletion impact for Manager tools and the full profile API."""
    effort = f" · effort {row['effort']}" if row.get("effort") else ""
    return (f"要删除 Agent Profile「{row['name']}」（{row['runtime_name']} · {row['provider']['name']} · "
            f"{row['model']['name']} · {row['model']['protocol']}"
            f"{effort}）吗？没有设置层、任务、定时任务或项目的可选列表在用它；删除后不能恢复。")


async def _changing_provider_route(call: Call) -> str | None:
    """What new endpoints or environment for an account do, for the user to confirm: every later run of its Agent
    Profiles goes there. The variables' names only, never their values; None for every other call. An API client is
    refused instead (``env_guard``)."""
    from .. import env_guard

    arguments = call.arguments
    action, client = arguments["action"], call.turn.client_id is not None
    if action not in ("register", "update") or not {"endpoints", "env"} & arguments.keys():
        return None
    # The operator's own ``/api/v1`` registration is the operator writing, not a model's call.
    if action == "register" and call.turn.channel == API_CHANNEL and not client:
        return None
    if action == "register" and "enabled" in arguments:
        return None  # refused by the call itself
    if action == "update":
        _required(arguments, "update", "provider")
    else:
        _check_registration(arguments)
    if "endpoints" in arguments:
        if not isinstance(arguments["endpoints"], list):
            raise OpError(ErrorCode.INVALID, "endpoints must be a list")
        for endpoint in arguments["endpoints"]:
            check_arguments(_PROVIDER_ENDPOINT, endpoint)
    if action == "register":
        fields = {key: value for key, value in arguments.items() if key != "action"}
        await answered(env_guard.provider_data(client, fields, None))
        after = await answered(profile_registry.preview_provider_create(fields))
        return "\n".join([f"要登记账户「{after['name']}」并使用下面的连接设置吗？用它的 Agent Profile 的每次运行都按"
                          "这些设置连接模型：", *_route_lines(arguments, after, None)])
    accounts = (await answered(profile_registry.list_providers()))["providers"]
    account = by_id_or_name(accounts, arguments["provider"], id_key="provider_id", what="provider")
    # Refused before the user is asked, as the change itself would be (a credential in env, a bad endpoint).
    fields = {key: value for key, value in arguments.items() if key not in {"action", "provider", "enabled"}}
    if client and not set(await answered(env_guard.provider_data(
            True, fields, account["provider_id"]))) & {"endpoints", "env"}:
        return None  # a client sent the stored route back: nothing about it changes
    after = await answered(profile_registry.preview_provider_update(account["provider_id"], fields))
    call.arguments["provider"] = account["provider_id"]  # the confirmed call changes this account, renamed or not
    lines = [f"要修改账户「{account['name']}」的连接设置吗？用它的 {account['profile_count']} 个 Agent Profile "
             "之后的每次运行都按新的设置连接模型：", *_route_lines(arguments, after, account)]
    return "\n".join(lines)


def _route_lines(arguments: Mapping[str, Any], after: Mapping[str, Any], before: Mapping[str, Any] | None) -> list[str]:
    """The endpoints and the variables' names the call gives, as the user is shown them. ``before``: the account
    being changed (None for a registration, which has nothing to remove)."""
    lines = []
    if "endpoints" in arguments:
        empty = "全部去掉" if before and before.get("endpoints") else "无"
        lines.append("- endpoint：" + ("；".join(f"{e['protocol']} → {e.get('base_url') or '运行时默认'}"
                                               for e in after["endpoints"]) or empty))
    if "env" in arguments:
        names = [entry["key"] for entry in after["env"]]
        empty = "全部去掉" if before and before.get("env") else "无"
        lines.append("- 环境变量：" + ("、".join(names) + "（值不显示）" if names else empty))
    return lines


async def _providers(call: Call) -> dict[str, Any]:
    arguments, action = call.arguments, call.arguments["action"]
    if action == "list":
        accounts = await answered(profile_registry.list_providers())
        return {"providers": [_provider_listed(p) for p in accounts["providers"]],
                "vendors": profile_registry.vendor_types_view()}
    if action == "register" and "enabled" in arguments:
        raise OpError(ErrorCode.INVALID, "a new account is enabled; use update to disable it")
    if "endpoints" in arguments:
        if not isinstance(arguments["endpoints"], list):
            raise OpError(ErrorCode.INVALID, "endpoints must be a list")
        for endpoint in arguments["endpoints"]:
            check_arguments(_PROVIDER_ENDPOINT, endpoint)
    from .. import env_guard

    client = call.turn.client_id is not None
    if action == "update":
        _required(arguments, action, "provider")
        provider_id = await _model_provider(arguments["provider"])
        given = {key: value for key, value in arguments.items() if key not in {"action", "provider", "enabled"}}
        fields = await answered(env_guard.provider_data(client, given, provider_id))
        if given and not fields and "enabled" not in arguments:  # a client sent only the stored route back
            answer = await answered(profile_registry.read_provider(provider_id))
        else:
            answer = await answered(profile_registry.update_provider(provider_id, fields)) \
                if fields or "enabled" not in arguments else {}
        if "enabled" in arguments:
            changed = await answered(profile_registry.set_provider_enabled(
                provider_id, arguments["enabled"], manager_id=call.manager_id if call.scoped else None))
            answer = {**changed, "warnings": [*answer.get("warnings", []), *changed.get("warnings", [])]}
    else:
        _check_registration(arguments)
        fields = await answered(env_guard.provider_data(
            client, {key: value for key, value in arguments.items() if key != "action"}, None))
        answer = await answered(profile_registry.create_provider(fields))
    provider = _provider_listed(answer["provider"])
    result = {"provider": provider, "warnings": answer.get("warnings", [])}
    if action == "register":
        result["note"] = KEY_NOTE.format(name=provider["name"])
    return result


def _check_registration(arguments: Mapping[str, Any]) -> None:
    _required(arguments, "register", "name", "vendor_type")
    try:
        vendor = VendorType(arguments["vendor_type"])
    except ValueError:
        raise OpError(ErrorCode.INVALID, "unknown vendor_type") from None
    if vendor.auth_kind is AuthKind.OAUTH:
        raise OpError(ErrorCode.INVALID, "select the builtin login account from looper_providers.list; "
                                         "register cannot copy login accounts")


# --- looper_models ---


async def _model_provider(wanted: Any) -> str:
    accounts = (await answered(profile_registry.list_providers()))["providers"]
    return by_id_or_name(accounts, wanted, id_key="provider_id", what="provider")["provider_id"]


async def _model_reference(wanted: Any) -> dict[str, Any]:
    # check_arguments handles only a subset of JSON Schema; enforce the oneOf here too.
    if isinstance(wanted, str):
        if not re.fullmatch(r"model-[a-zA-Z0-9-]+", wanted):
            raise OpError(ErrorCode.INVALID, "model must be an id or full {provider, name, protocol} reference; "
                                             "use looper_models.list to choose an exact model")
        return (await answered(profile_registry.get_model(wanted)))["model"]
    reference = check_arguments(_MODEL_REFERENCE["oneOf"][1], wanted)
    provider_id = await _model_provider(reference["provider"])
    rows = (await answered(profile_registry.list_models(provider_id=provider_id)))["models"]
    match = next((row for row in rows if row["name"] == reference["name"]
                  and row["protocol"] == reference["protocol"]), None)
    if match is None:
        raise OpError(ErrorCode.NOT_FOUND, "no model with this provider, exact name and protocol; "
                                           "use looper_models.list")
    return match


async def _models(call: Call) -> dict[str, Any]:
    arguments, action = call.arguments, call.arguments["action"]
    if action == "list":
        filters = {}
        if arguments.get("provider") is not None:
            filters["provider_id"] = await _model_provider(arguments["provider"])
        if arguments.get("runtime") is not None:
            from ...db import profile_registry as db_registry

            rows = [{**row, "runtime_id": row["id"]} for row in await db_registry.list_runtimes()]
            filters["runtime_id"] = by_id_or_name(rows, arguments["runtime"], id_key="runtime_id",
                                                   what="runtime", keys=("name", "type"))["runtime_id"]
        return await answered(profile_registry.list_models(**filters))
    fields = {key: arguments[key] for key in _MODEL_SETTINGS if key in arguments}
    if action == "create":
        _required(arguments, action, "provider", "name", "protocol")
        fields.update(provider_id=await _model_provider(arguments["provider"]), name=arguments["name"],
                      protocol=arguments["protocol"])
        return await answered(profile_registry.create_model(fields))
    _required(arguments, action, "model")
    model = await _model_reference(arguments["model"])
    if action == "update":
        if any(key in arguments for key in ("provider", "name", "protocol", "runtime")):
            raise OpError(ErrorCode.INVALID, "update only changes model settings; identity is immutable")
        return await answered(profile_registry.update_model(model["model_id"], fields))
    return await answered(profile_registry.delete_model(model["model_id"]))


async def _deleting_model(call: Call) -> str | None:
    if call.arguments["action"] != "delete":
        return None
    _required(call.arguments, "delete", "model")
    model = await _model_reference(call.arguments["model"])
    if model["builtin"]:
        raise OpError(ErrorCode.INVALID, "a builtin model cannot be deleted")
    if model["profile_count"]:
        raise OpError(ErrorCode.CONFLICT,
                      "this model still has Agent Profile references: remove or repoint them first")
    # Freeze the exact target for confirmation, even if its provider is later renamed.
    call.arguments["model"] = model["model_id"]
    return (f"要删除模型「{model['provider_name']} · {model['name']} · {model['protocol']}」"
            f"（{model['model_id']}）吗？没有 Agent Profile 引用它；账户、endpoint 和其他模型不受影响。删除后不能恢复。")


# --- looper_catalog ---


def _install_listed(view: Mapping[str, Any]) -> dict[str, Any]:
    return {"install_id": view["install_id"], "scope": view["scope"], "project": view["project_name"],
            "roles": view["roles"], "enabled": view["enabled"]}


def _item_listed(view: Mapping[str, Any]) -> dict[str, Any]:
    return {"item_id": view["item_id"], "kind": view["kind"], "name": view["qualified_name"],
            "description": clip(view["description"] or "", 160) or None, "project": view["owner_project_name"],
            "manager_install_count": view["manager_install_count"]}


async def _catalog_impact(call: Call) -> str | None:
    """What installing an MCP server, or enabling an install of one again, does, for the user to confirm; None for
    every other call (a skill or plugin installs at once). The confirmed call is bound to the item, its
    configuration as shown and the project, by id (``call.confirmation``)."""
    arguments, action = call.arguments, call.arguments["action"]
    asked = None
    if action == "install":
        _required(arguments, action, "item")
        project = await project_named(arguments["project"]) if arguments.get("project") is not None else None
        items = (await answered(catalog.catalog_view()))["items"]
        item = by_id_or_name(items, arguments["item"], id_key="item_id", what="catalog item",
                             keys=("qualified_name", "name"))
        asked = await answered(catalog.mcp_install_impact({
            "item_id": item["item_id"], "scope": "project" if project else "global",
            **({"project_id": project["id"]} if project else {}), **_given(arguments, ("roles",))}))
    elif action == "update" and arguments.get("enabled") is True:
        _required(arguments, action, "install_id")
        asked = await answered(catalog.mcp_enable_impact(arguments["install_id"],
                                                         _given(arguments, ("roles", "enabled"))))
    if asked is None:
        return None
    call.confirmation.update(asked.binding())
    return asked.text


async def _catalog(call: Call) -> dict[str, Any]:
    arguments, action = call.arguments, call.arguments["action"]
    bound = call.confirmation if call.confirmation.get("item_sha256") else None  # a confirmed MCP install
    project = (await project_named(arguments["project"]) if arguments.get("project") is not None and bound is None
               else None)
    if action == "list":
        if project is not None:
            view = await answered(catalog.project_view(project["id"]))
            return {"project": project["name"], "installs": [
                {**_install_listed(entry), "inherited": entry["inherited"], "item": _item_listed(entry["item"])}
                for entry in view["installs"]]}
        view = await answered(catalog.catalog_view())
        return {"items": [{**_item_listed(item), "installs": [_install_listed(i) for i in item["installs"]]}
                          for item in view["items"]]}
    if action == "install":
        _required(arguments, action, "item")
        if bound is not None:  # where the user confirmed it, renamed or not
            item_id, project_id = bound["item_id"], bound["project_id"]
        else:
            items = (await answered(catalog.catalog_view()))["items"]
            item_id = by_id_or_name(items, arguments["item"], id_key="item_id", what="catalog item",
                                    keys=("qualified_name", "name"))["item_id"]
            project_id = project["id"] if project else None
        data = {"item_id": item_id, "scope": "project" if project_id else "global",
                **({"project_id": project_id} if project_id else {}), **_given(arguments, ("roles",))}
        answer = await answered(catalog.install(data, expected_sha256=bound["item_sha256"] if bound else None))
        return {"install": _install_listed(answer["install"]), "item": _item_listed(answer["item"]),
                "note": "it loads from each agent's next run on"}
    _required(arguments, action, "install_id")
    if action == "update":
        answer = await answered(catalog.update_install(arguments["install_id"], _given(arguments, ("roles", "enabled")),
                                                       expected_sha256=bound["item_sha256"] if bound else None))
        return {"install": _install_listed(answer["install"]), "item": _item_listed(answer["item"])}
    answer = await answered(catalog.uninstall(arguments["install_id"]))
    return {"deleted": arguments["install_id"], "item": _item_listed(answer["item"])}


# --- looper_costs ---

_SPEND_NOTE = ("provider_priced_usd is money (runs with an API key); equivalent_usd is a runtime's own login (a "
               "subscription) at API prices, not money spent. A running run's cost is not known yet.")


def _moment(raw: str, name: str, *, end: bool) -> datetime:
    """A day (YYYY-MM-DD) or a date-time in ISO 8601, in the server's time zone when it names none; a day as the end
    counts whole."""
    text = raw.strip()
    try:
        day = date.fromisoformat(text)
    except ValueError:
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            raise OpError(ErrorCode.INVALID, f"{name} must be a day (YYYY-MM-DD) or an ISO 8601 date-time, not "
                                             f"{raw!r}") from None
        return moment if moment.tzinfo is not None else moment.astimezone()
    start = datetime.combine(day + timedelta(days=1) if end else day, datetime.min.time()).astimezone()
    return start


def _range(arguments: Mapping[str, Any]) -> tuple[datetime | None, datetime | None]:
    period = arguments.get("period")
    if period is not None and (arguments.get("since") or arguments.get("until")):
        raise OpError(ErrorCode.INVALID, "give period, or since and until, not both")
    if period is not None:
        from ..overview import local_midnight

        today = local_midnight()
        start = {"today": today, "this_week": today - timedelta(days=today.weekday()),
                 "this_month": today.replace(day=1)}[period]
        return start, None
    since = _moment(arguments["since"], "since", end=False) if arguments.get("since") else None
    until = _moment(arguments["until"], "until", end=True) if arguments.get("until") else None
    if since is not None and until is not None and until <= since:
        raise OpError(ErrorCode.INVALID, "until must be after since")
    return since, until


async def _costs(call: Call) -> dict[str, Any]:
    arguments = call.arguments
    if arguments.get("task_id") is not None:
        if any(arguments.get(name) is not None for name in ("project", "period", "since", "until")):
            raise OpError(ErrorCode.INVALID, "a task's cost is its whole cost: give task_id alone")
        task = await _task(arguments["task_id"])
        cost = (await db_llm_records.task_costs([task["id"]]))[task["id"]]
        return {"task_id": task["id"], "name": task["name"], "status": task["status"], "cost": cost,
                "note": "cost_usd is its Planner's, Workers' and Reviewers' runs, as the task page shows it; "
                        "by_model splits those runs by model and adds up to it; manager_by_model is the Manager's turns "
                        "about the task, which neither cost_usd nor the task's spend cap counts"}
    since, until = _range(arguments)
    manager_id = call.manager_id if call.scoped else None
    project = (await project_named(arguments["project"], manager_id=manager_id)
               if arguments.get("project") is not None else None)
    project_id = project["id"] if project else None
    answer: dict[str, Any] = {"since": since, "until": until, **({"project": project["name"]} if project else {}),
                              "total": await db_llm_records.spend_since(since, until=until, project_id=project_id,
                                                                        manager_id=manager_id)}
    tasks = await db_llm_records.task_spend(since, until, project_id=project_id, manager_id=manager_id)
    if project is not None:
        answer["tasks"] = [{key: row[key] for key in ("task_id", "name", "provider_priced_usd", "equivalent_usd",
                                                     "runs", "cost_status")} for row in tasks[:COST_TASKS_LISTED]]
        answer["more_tasks"] = max(0, len(tasks) - COST_TASKS_LISTED)
    else:
        by_project: dict[str | None, dict[str, Any]] = {}
        for row in tasks:
            entry = by_project.setdefault(row["project_id"], {"project": row["project_name"], "provider_priced_usd": 0.0,
                                                              "equivalent_usd": 0.0, "runs": 0, "tasks": 0,
                                                              "cost_status": CostStatus.KNOWN.value})
            for key in ("provider_priced_usd", "equivalent_usd", "runs"):
                entry[key] += row[key]
            entry["tasks"] += 1
            if row["cost_status"] == CostStatus.UNKNOWN.value:
                entry["cost_status"] = CostStatus.UNKNOWN.value
        answer["projects"] = sorted(by_project.values(),
                                    key=lambda e: -(e["provider_priced_usd"] + e["equivalent_usd"]))
        answer["note_projects"] = "projects counts its tasks' runs; the total also counts the Manager's"
    answer["note"] = _SPEND_NOTE
    return answer


# --- looper_config_export ---

EXPORT_DIR = "exports"
EXPORT_NOTE = ("The file uses looper-config/v5 and includes scenario Manager definitions and task templates "
               "when any exist. Secret values are placeholders: `loopercli config export <file> --include-secrets` includes them. "
               "Import with `loopercli config import <file>` (preview), then `loopercli config import --apply "
               "<import_id>` and `loopercli confirm <confirmation_id>`, or the dashboard's "
               "Settings → Import / Export; its schedules come in disabled.")


async def _config_export(call: Call) -> dict[str, Any]:
    """Write the portable configuration file, without secrets, into the runtime directory's
    ``exports``: never a path from chat."""
    from ...db.connection import get_pool
    from ..config_transfer import write_export

    if call.platform.runtime_root is None:
        raise OpError(ErrorCode.UNAVAILABLE, "this server has no runtime directory to write the file into")
    folder = Path(call.platform.runtime_root) / EXPORT_DIR
    await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
    path = folder / f"looper-config-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}.json"
    include_projects = bool(call.arguments.get("include_projects"))
    async with get_pool().acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        summary = await write_export(conn, path, include_projects=include_projects, include_secrets=False)
    return {"path": str(path), "format": summary.format, "bytes": summary.bytes, "counts": summary.counts,
            "bots_left_out": summary.bots_left_out, "secrets_left_out": summary.secrets, "path_documents_to_repoint": summary.repoint, "note": EXPORT_NOTE}


# --- The tools ---

_PROJECT = {"type": "string", "minLength": 1, "description": "The project's name."}
_ROLES = {"type": "array", "items": {"type": "string"}, "description": "Of manager (global only), planner, worker, reviewer; default all."}

_PROTOCOL = {"type": "string", "enum": [p.value for p in ApiProtocol]}
_PROVIDER_ENDPOINT = {
    "type": "object", "required": ["protocol", "base_url"], "additionalProperties": False,
    "properties": {"protocol": _PROTOCOL, "base_url": {"type": "string"}},
}
_MODEL_REFERENCE = {"oneOf": [
    {"type": "string", "minLength": 1, "pattern": "^model-[a-zA-Z0-9-]+$", "description": "Model id from list."},
    {"type": "object", "required": ["provider", "name", "protocol"], "additionalProperties": False,
     "properties": {"provider": {"type": "string", "minLength": 1}, "name": MODEL_NAME_SCHEMA,
                    "protocol": _PROTOCOL}},
]}
_MODEL_SETTINGS = {
    "context_window": {"type": ["integer", "null"]},
    **{field: {"type": ["number", "null"]} for field in profile_registry.PRICE_FIELDS},
    "efforts": {"type": ["array", "null"], "items": {"type": "string"}},
    "background_model": {**MODEL_NAME_SCHEMA, "type": ["string", "null"]},
    "chat_dialect": {"type": ["string", "null"],
                     "enum": [None, *[dialect.value for dialect in ChatDialect]],
                     "description": "OpenAI Chat Completions dialect; null uses the provider vendor default. "
                                    "Applies only to openai-chat models."},
}


TOOLS: tuple[Tool, ...] = (
    Tool(
        name="looper_projects",
        description="Projects: list; get one; create (name, and the work_dir and background the user gave; never "
                    "pick a directory); update its name, work_dir, background or dependency_conditions (a work_dir change asks the user first "
                    "when enabled or queued command schedules run in its directory); delete one with its tasks and schedules, "
                    "stopping its running tasks first (the user confirms first); move its directory and files to an "
                    "absolute to path (omit to to use the configured projects root). Move asks the user first, "
                    "rewrites command and agent schedule directories, preserves the old path with a symbolic link "
                    "unless link_old is false, and refuses running tasks, commands or gates without interrupting them. "
                    "dependency_conditions enables composed step readiness conditions (AND, OR and k-of).",
        schema={
            "type": "object", "required": ["action"], "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["list", "get", "create", "update", "delete", "move"]},
                "project": {**_PROJECT, "description": "The project (get, update, delete, move)."},
                "name": {"type": "string", "minLength": 1, "description": "create: its name; update: its new name."},
                "work_dir": {"type": "string", "description": "Its default absolute directory; '' for none."},
                "background": {"type": "string", "description": "What its agents should know."},
                "default_manager_id": {"type": ["string", "null"],
                                       "description": "Default dispatch Manager/Bot id for tasks in this project; "
                                                      "null or '' clears back to the default Manager ('manager')."},
                "dependency_conditions": {"type": ["string", "null"], "enum": ["on", "off", None],
                                          "description": "update: enable, disable or inherit step readiness conditions."},
                "to": {"type": "string", "description": "move: absolute destination; omit for projects root / safe project name."},
                "link_old": {"type": "boolean", "description": "move: retain the old path as a symbolic link (default true)."},
            },
        },
        risk=Risk.WRITE, run=_projects, escalate=_confirming_project, read_actions=frozenset({"list", "get"}),
    ),
    Tool(
        name="looper_agent_profiles",
        description="Agent Profiles: runtime, LLM model and runtime options. List; create; update; delete one "
                    "nothing uses with confirmation. Select a role's profile with looper_settings.",
        schema={
            "type": "object", "required": ["action"], "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["list", "create", "update", "delete"]},
                "profile": {"type": "string", "minLength": 1, "description": "Its id or name (update, delete)."},
                "name": {"type": "string", "minLength": 1, "description": "create: its name; update: its new name."},
                "runtime": {"type": "string", "description": "A runtime's id, name or type."},
                "model": _MODEL_REFERENCE,
                "effort": {"type": ["string", "null"],
                           "description": "Choose from the runtime type's effort_levels returned by list; "
                                          "when null, shared levels are low, medium, high, xhigh, max. "
                                          "A null effort uses the runtime's default."},
                "agent_teams": {"type": "boolean", "description": "Claude Code only."},
                "web_search": {"type": "boolean", "description": "Default true. Only Grok supports false; "
                               "false disables web search and web fetch tools."},
                "custom_prompt": {"type": "string", "description": "Text placed first in this profile's system "
                                  "prompt, before the harness; empty adds nothing."},
                "fallback_profile_id": {"type": ["string", "null"],
                                        "description": "Fallback Agent Profile id; null clears it."},
            },
        },
        risk=Risk.WRITE, run=_profiles, escalate=_confirming_profile, read_actions=frozenset({"list"}),
    ),
    Tool(
        name="looper_providers",
        description="LLM accounts: list vendors and accounts; register an API-key account without its key; "
                    "update an account's name, endpoints, env, max_concurrency or enabled. "
                    "Never take or pass a key; the user enters it on the dashboard.",
        schema={
            "type": "object", "required": ["action"], "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["list", "register", "update"]},
                "provider": {"type": "string", "minLength": 1, "description": "Account id or name (update)."},
                "name": {"type": "string", "minLength": 1},
                "vendor_type": {"type": "string", "enum": [v.value for v in VendorType if v not in (VendorType.ACP_COMMAND, VendorType.AGY_LOGIN)]},
                # Structured arrays are checked by the shared HTTP registry, beyond check_arguments' subset.
                "endpoints": {"oneOf": [{"type": "array", "items": _PROVIDER_ENDPOINT}]},
                "env": {"oneOf": [{"type": "array", "items": {
                    "type": "object", "required": ["key", "value"], "additionalProperties": False,
                    "properties": {"key": {"type": "string"}, "value": {"type": "string"}}}}]},
                "max_concurrency": {"type": ["integer", "null"]},
                "enabled": {"type": "boolean", "description": "update: false disables the account: its Agent "
                            "Profiles keep their selections but do not run until it is enabled again. "
                            "Built-in login accounts take only this."},
            },
        },
        risk=Risk.WRITE, run=_providers, escalate=_changing_provider_route, read_actions=frozenset({"list"}),
    ),
    Tool(
        name="looper_models",
        description="LLM models: list (optionally compatible with a runtime); create; update settings; delete an "
                    "unused model with confirmation. A model is one provider, exact name and protocol; use its "
                    "id or full reference. chat_dialect selects the openai-chat translation dialect; null uses "
                    "the provider vendor default.",
        schema={
            "type": "object", "required": ["action"], "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["list", "create", "update", "delete"]},
                "provider": {"type": "string", "minLength": 1, "description": "Account id or name (list, create)."},
                "runtime": {"type": "string", "minLength": 1, "description": "Runtime id, name or type (list)."},
                "name": {**MODEL_NAME_SCHEMA, "description": "Exact model name (create)."},
                "protocol": _PROTOCOL,
                "model": _MODEL_REFERENCE,
                **_MODEL_SETTINGS,
            },
        },
        risk=Risk.WRITE, run=_models, escalate=_deleting_model, read_actions=frozenset({"list"}),
    ),
    Tool(
        name="looper_catalog",
        description="Skills, plugins and MCP servers: list with installs (with project: what reaches it); install "
                    "an item globally or in a project, for some roles; update an install's roles or enabled; "
                    "uninstall. Agents load it from their next run.",
        schema={
            "type": "object", "required": ["action"], "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["list", "install", "update", "uninstall"]},
                "project": {**_PROJECT, "description": "A project (list, install); leave out for global."},
                "item": {"type": "string", "description": "Its id or name (install)."},
                "install_id": {"type": "string", "description": "From list (update, uninstall)."},
                "roles": _ROLES,
                "enabled": {"type": "boolean"},
            },
        },
        risk=Risk.WRITE, run=_catalog, escalate=_catalog_impact, read_actions=frozenset({"list"}),
    ),
    Tool(
        name="looper_config_export",
        description="Export looper-config/v5 (profiles, providers, settings, channels, skills, MCP, and scenario "
                    "Manager definitions and task templates when any exist) to a file on "
                    "this machine, never with secrets; include_projects adds each project and its schedules.",
        schema={"type": "object", "additionalProperties": False,
                "properties": {"include_projects": {"type": "boolean"}}},
        risk=Risk.READ, run=_config_export,
    ),
    Tool(
        name="looper_costs",
        description="Spending: one task's cost; or a time range's (default all time) by project, or with project "
                    "by its tasks. Money and subscription equivalent apart.",
        schema={
            "type": "object", "additionalProperties": False,
            "properties": {
                "task_id": _TASK_ID,
                "project": _PROJECT,
                "period": {"type": "string", "enum": ["today", "this_week", "this_month"]},
                "since": {"type": "string", "description": "A day (YYYY-MM-DD) or ISO date-time."},
                "until": {"type": "string", "description": "As since; a day counts whole."},
            },
        },
        risk=Risk.READ, run=_costs, task_id=_task_argument,
    ),
)
