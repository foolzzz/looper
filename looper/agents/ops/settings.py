"""The Manager's settings tool (Manager tools RFC, section 7): the layers every agent inherits, a role's timeout,
the Agent Profiles a project's Planners may choose, and the operator's knowledge vault.

A layer changes as the dashboard changes it (``agent_settings.update_system``,
``update_role``, ``update_project``: the shared defaults, a role, a project, a
role in a project), a role's timeout as Settings → Roles saves it
(``db.role_configs``), and the list as the project's Settings tab does
(``projects.set_allowed_profiles``, with the profiles the call adds and
without those it removes), so each refuses with the dashboard's message. A change is ``write``, but ``high`` when it changes the shared
defaults, a role's default concurrency limit (how many of each task's Workers or
Reviewers run at once when the task sets none) or raises a spend cap (a run's
cap any role would run with goes up, or away):
the user is shown each value before and after, and confirms first. A knowledge vault change always asks first
too: it lets a project's agents read the notes and write in its writable folders. In a turn that holds outside
content, so does a new harness prompt or boundaries (``prompt_fields``). A limit
set lets what waits check again (``recheck_limits``), as the dashboard does.

An environment variable of any layer reaches every later run that inherits it, so a call that sets, changes or
removes one outside ``ENV_NAMES_WITHOUT_CONFIRMATION`` asks first too, and only the operator may make it (an
``/api/v1`` call with the operator's own token is the operator writing directly, and runs at once as before). What
is confirmed is bound to the layer and to the environment it had then.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import cache
from typing import Any

from ...db import agent_sessions as db_agent_sessions, system_settings
from ...db import agent_setting_layers as db_layers, profile_registry as db_profiles, role_configs as db_roles
from ...db import projects as db_projects
from .. import agent_settings, processor_provider_notice, projects, schedules, scheduler_settings, vault, wait_service, waits
from ..advice_lint import mask_secrets
from ..log_redaction import redact
from ..agent_settings import (
    CONCURRENCY_MAX, EMPTY_LAYER, PROJECT_ROLES, TASK_ROLES, TOOL_ROLES, AgentType, Layer, LayerValues,
    SettingsError,
)
from ..agent_settings import default_concurrency, index_layers, layer_update, resolve
from ..llmrec import settings as llmrec_settings
from ..project_execution import format_usd
from ..tiers.journal import clip
from ..tiers.worker import recheck_limits
from . import API_CHANNEL, Call, ErrorCode, OpError, Risk, Tool, Turn, prompt_fields
from .concurrency import COUNTS, shown
from .config import answered, by_id_or_name, project_named

logger = logging.getLogger(__name__)

# A role's timeout per turn or run, at most (as a configuration import takes it).
TIMEOUT_MAX_SECONDS = 365 * 86400
FIELD_WORDS = {"harness_prompt": "Harness prompt", "profile_id": "Agent Profile", "env": "环境变量",
               "run_budget_usd": "每次运行的花费上限", "max_concurrency": "并发上限", "timeout_seconds": "超时",
               "boundaries": "规划者定义的角色的边界"}
LIMIT_NOTE = "调低不会停止正在运行的工作：超出的运行完为止，新的会等待；调高后排队的会立即开始。"
# The values that are text in later runs' system prompts.
_PROMPT_FIELDS = ("harness_prompt", "boundaries")
# The roles this tool sets and shows: the processor is configured on the dashboard.
_TOOL_ROLES = tuple(role.value for role in TOOL_ROLES)


@dataclass(frozen=True)
class _Place:
    """The layer a call changes: the shared defaults, a role, a project, or a role in a project."""

    layer: Layer
    role: AgentType | None
    project: Mapping[str, Any] | None

    @property
    def project_id(self) -> str | None:
        return self.project["id"] if self.project else None

    @property
    def roles(self) -> tuple[AgentType, ...]:
        """The roles whose settings it changes that this tool shows."""
        if self.role is not None:
            return (self.role,)
        return TASK_ROLES if self.project else TOOL_ROLES

    @property
    def affected(self) -> tuple[AgentType, ...]:
        """Every role whose settings it changes, the processor's too: a cap it raises for any of them is confirmed."""
        if self.role is not None:
            return (self.role,)
        return PROJECT_ROLES if self.project else agent_settings.GLOBAL_ROLES

    @property
    def name(self) -> str:
        project = f"project {self.project['name']}" if self.project else ""
        return {Layer.SYSTEM: "shared defaults", Layer.ROLE: f"role {self.role.value if self.role else ''}",
                Layer.PROJECT: project, Layer.ROLE_PROJECT: f"{self.role.value if self.role else ''} in {project}"
                }[self.layer]

    @property
    def words(self) -> str:
        """The layer's settings as the user is shown them."""
        if self.layer is Layer.SYSTEM:
            return "共用默认（Settings → Roles → Shared defaults：所有角色都继承，下层设置的除外）"
        role = self.role.value.capitalize() if self.role else ""
        if self.layer is Layer.ROLE:
            return f"角色 {role} 在所有项目里的设置"
        name = self.project["name"] if self.project else ""
        return f"项目「{name}」的设置" if self.layer is Layer.PROJECT else f"项目「{name}」里 {role} 的设置"


async def _place(arguments: Mapping[str, Any], project_id: str | None = None) -> _Place:
    """The layer the arguments name; ``project_id``: the project the user was shown when asked to confirm."""
    role = AgentType(arguments["role"]) if arguments.get("role") else None
    if arguments.get("project") is None:
        return _Place(Layer.ROLE if role else Layer.SYSTEM, role, None)
    if role is AgentType.MANAGER:
        raise OpError(ErrorCode.INVALID, "the manager spans every project: set it without project")
    if project_id is None:
        project = await project_named(arguments["project"])
    elif (project := await db_projects.get_project(project_id)) is None:
        raise OpError(ErrorCode.NOT_FOUND, "the project no longer exists")
    return _Place(Layer.ROLE_PROJECT if role else Layer.PROJECT, role, project)


async def _layers(place: _Place) -> dict[Any, LayerValues]:
    return index_layers(await db_layers.list_layers(place.project_id), place.project_id)


async def _layer_data(place: _Place, values: Mapping[str, Any]) -> dict[str, Any]:
    """``values`` as the dashboard's layer update takes them: ``profile`` (an id or a name) as ``profile_id``, ``env``
    as its list; a ``timeout_seconds`` left out (a role's own, not a layer's)."""
    data: dict[str, Any] = {}
    for name, value in values.items():
        if name == "timeout_seconds":
            if place.layer is not Layer.ROLE:
                raise OpError(ErrorCode.INVALID, "timeout_seconds is a role's own (Settings → Roles): give role "
                                                 "without project")
        elif name == "profile":
            from ..acp_guards import AcpSelectionError, refuse_profile

            try:
                await refuse_profile(value, "looper_settings")
            except AcpSelectionError as exc:
                raise OpError(ErrorCode.FORBIDDEN, str(exc)) from None
            data["profile_id"] = None if value is None else by_id_or_name(
                await db_profiles.list_profiles(), value, id_key="id", what="Agent Profile")["id"]
        elif name == "env":
            data["env"] = None if value is None else [{"key": key, "value": item} for key, item in value.items()]
        else:
            data[name] = value
    return data


def _checked(place: _Place, data: Mapping[str, Any]) -> dict[str, Any]:
    """``data`` as the layer would store it (``layer_update``), refused as the dashboard refuses it."""
    try:
        return layer_update(dict(data), place.layer, place.role) if data else {}
    except SettingsError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None


def _after(layers: Mapping[Any, LayerValues], place: _Place, checked: Mapping[str, Any]) -> dict[Any, LayerValues]:
    """``layers`` once the place's layer has ``checked``'s values (only the budget and the limit matter here)."""
    key = (place.layer, place.role)
    now = layers.get(key, EMPTY_LAYER)
    fields = {name: checked[name] for name in ("run_budget_usd", "max_concurrency") if name in checked}
    return {**layers, key: replace(now, **fields)}


def _raises_a_cap(place: _Place, layers: Mapping[Any, LayerValues], checked: Mapping[str, Any]) -> bool:
    """Whether a run of one of the place's roles would get a higher spend cap, or none instead of one."""
    if "run_budget_usd" not in checked:
        return False
    after = _after(layers, place, checked)
    for role in place.affected:
        before_cap = resolve(role, layers, place.project_id).max_budget_usd
        after_cap = resolve(role, after, place.project_id).max_budget_usd
        if before_cap is not None and (after_cap is None or after_cap > before_cap):
            return True
    return False


def _shown_value(name: str, value: Any, profiles: Mapping[str, str]) -> str:
    """A layer's own value as the user is shown it."""
    if value in (None, [], ""):
        return "未设置（继承上一层）"
    if name in ("harness_prompt", "boundaries"):
        return f"自定义（{len(value)} 字：{clip(' '.join(value.split()), 40)}）"
    if name == "profile_id":
        return profiles.get(value, value)
    if name == "env":
        return ", ".join(f"{e['key']}={'（取消继承）' if e['value'] is None else e['value']}" for e in value)
    if name == "run_budget_usd":
        return f"${format_usd(value)}"
    return str(value)


_SCHEDULER_WORDS = {"min_interval_seconds": "定时任务的最小间隔", "run_timeout_seconds": "定时任务的默认运行超时",
                    "run_retention_days": "定时任务的运行记录保留天数",
                    "session_context_max_tokens": "Planner 会话上下文上限"}
_WAIT_WORDS = {"max_wait_seconds": "单步最长等待时间", "min_check_seconds": "等待检查的最小间隔"}
_SOURCE_WORDS = {"setting": "设置", "env": "旧环境变量", "built-in": "内置默认"}


def _scheduler_values(arguments: Mapping[str, Any]) -> dict[str, Any]:
    values = arguments.get("scheduler")
    if not isinstance(values, Mapping) or not values:
        raise OpError(ErrorCode.INVALID, "scheduler: give min_interval_seconds, run_timeout_seconds and/or "
                                         "run_retention_days (days a finished schedule run is kept; each schedule "
                                         "keeps its newest 100) (null: the built-in)")
    return dict(values)


def _seconds(value: int | None) -> str:
    return "不限" if value is None else f"{value} 秒"


def _scheduler_shown(entry: Mapping[str, Any], *, days: bool = False, unit: str | None = None) -> str:
    value = f"{entry['value']} {unit}" if unit else f"{entry['value']} 天" if days else _seconds(entry['value'])
    return f"{value}（{_SOURCE_WORDS[entry['source']]}）"


async def _scheduler_confirming(call: Call) -> str:
    """What changing the scheduler's settings does, for the user to confirm."""
    values = _scheduler_values(call.arguments)
    try:
        scheduler_settings.checked(values)
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    before = await scheduler_settings.settings_view()
    lines = ["要修改定时任务的系统设置吗？"]
    for name, value in values.items():
        days = name == "run_retention_days"
        unit = "tokens" if name == "session_context_max_tokens" else "天" if days else "秒"
        session_unit = unit if name in scheduler_settings.SESSION_SETTING_LIMITS else None
        built_in = (f"{before[name]['built_in']} {unit}" if session_unit or days else
                    _seconds(before[name]['built_in']))
        after = f"{value} {unit}" if value is not None else f"内置默认 {built_in}"
        shown = _scheduler_shown(before[name], days=days, unit=session_unit)
        lines.append(f"- {_SCHEDULER_WORDS[name]}：{shown} → {after}")
    lines.append("最小间隔决定定时任务最频繁能多久触发一次（已保存的不会重新检查）；默认运行超时只影响之后开始的运行。")
    return "\n".join(lines)


async def _scheduler_set(call: Call) -> dict[str, Any]:
    values = _scheduler_values(call.arguments)
    before = await scheduler_settings.settings_view()
    after = await answered(schedules.update_scheduler_settings(values))
    return {"changes": [{"setting": name, "before": _scheduler_shown(before[name], days=name == "run_retention_days",
                            unit={"session_context_max_tokens": "tokens"}.get(name)),
                         "after": _scheduler_shown(after[name], days=name == "run_retention_days",
                            unit={"session_context_max_tokens": "tokens"}.get(name))}
                        for name in values]}


def _wait_values(arguments: Mapping[str, Any]) -> dict[str, int | None]:
    try:
        return waits.checked(arguments.get("waits"))
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None


async def _wait_confirming(call: Call) -> str:
    values = _wait_values(call.arguments)
    before = await waits.settings_view()
    lines = ["要修改等待步骤的系统限制吗？"]
    for name, value in values.items():
        after = f"{value} 秒" if value is not None else f"内置默认 {before[name]['default']} 秒"
        lines.append(f"- {_WAIT_WORDS[name]}：{_scheduler_shown(before[name])} → {after}")
    lines.append("最长等待时间约束之后规划或延长的等待步骤；最小检查间隔限制新等待步骤的检查频率。")
    return "\n".join(lines)


async def _wait_set(call: Call) -> dict[str, Any]:
    values = _wait_values(call.arguments)
    before = await waits.settings_view()
    after = await answered(wait_service.update_settings(values))
    return {"changes": [{"setting": name, "before": before[name], "after": after[name]} for name in values]}


def _llmrec_values(arguments: Mapping[str, Any]) -> dict[str, Any]:
    values = arguments.get("llmrec")
    if not isinstance(values, Mapping) or not values:
        raise OpError(ErrorCode.INVALID, "llmrec: give retention_days and/or max_total_mb (null: the built-in)")
    try:
        return llmrec_settings.checked(values)
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None


def _llmrec_shown(name: str, entry: Mapping[str, Any]) -> str:
    unit = "天" if name == "retention_days" else "MiB"
    return f"{entry['value']} {unit}（{_SOURCE_WORDS[entry['source']]}）"


async def _llmrec_confirming(call: Call) -> str:
    values = _llmrec_values(call.arguments)
    before = await llmrec_settings.settings_view()
    lines = ["要修改请求录制的系统保留限制吗？"]
    for name, value in values.items():
        unit = "天" if name == "retention_days" else "MiB"
        after = f"{value} {unit}" if value is not None else f"内置默认 {before[name]['built_in']} {unit}"
        lines.append(f"- {name}：{_llmrec_shown(name, before[name])} → {after}")
    lines.append("限制从下一次每小时清理生效；超龄或超出容量的最旧请求会被永久删除。")
    return "\n".join(lines)


async def _llmrec_set(call: Call) -> dict[str, Any]:
    values = _llmrec_values(call.arguments)
    before = await llmrec_settings.settings_view()
    await system_settings.put_settings({"llmrec." + name: None if value is None else str(value)
                                        for name, value in values.items()})
    after = await llmrec_settings.settings_view()
    return {"changes": [{"setting": name, "before": before[name], "after": after[name]} for name in values]}


def _gateway_view(view: Mapping[str, Any]) -> dict[str, Any]:
    # Only configuration belongs in chat, never credentials or client setup commands.
    return {name: view[name] for name in ("enabled", "port", "aliases")}


async def _gateway_change(call: Call) -> tuple[str, dict[str, Any]]:
    from ..v1_domains import gateway

    values = call.arguments.get("gateway")
    if not isinstance(values, Mapping) or not values:
        raise OpError(ErrorCode.INVALID, "gateway: to read the gateway use view; to change it give enabled/port, "
                                         "alias_set {alias, model_id}, or alias_delete")
    if call.platform.runtime_root is None:
        raise OpError(ErrorCode.UNAVAILABLE, "local gateway runtime unavailable")
    if set(values) <= {"enabled", "port"}:
        action, arguments = "update", dict(values)
        if "enabled" not in arguments:
            arguments["enabled"] = (await gateway.settings(call.platform.runtime_root))["enabled"]
    elif set(values) == {"alias_set"} and isinstance(values["alias_set"], Mapping):
        action, arguments = "alias_set", dict(values["alias_set"])
    elif set(values) == {"alias_delete"}:
        action, arguments = "alias_delete", {"alias": values["alias_delete"]}
    else:
        raise OpError(ErrorCode.INVALID, "gateway: change enabled/port, one alias_set, or one alias_delete per call")
    await gateway.check_change(action, arguments)
    return action, arguments


async def _gateway_confirming(call: Call) -> str:
    from ..v1_domains import gateway

    action, arguments = await _gateway_change(call)
    before = _gateway_view(await gateway.settings(call.platform.runtime_root))
    lines = ["要修改本地 LLM 网关设置吗？"]
    if action == "update":
        for name in call.arguments["gateway"]:
            if before[name] != arguments[name]:
                lines.append(f"- {name}：{before[name]} → {arguments[name]}")
    else:
        alias = arguments["alias"]
        binding = next((row["model_id"] for row in before["aliases"] if row["alias"] == alias), "未设置")
        after = arguments["model_id"] if action == "alias_set" else "未设置"
        lines.append(f"- alias {alias}：{binding} → {after}")
    return "\n".join(lines)


async def _gateway_set(call: Call) -> dict[str, Any]:
    from ..v1_domains import gateway

    action, arguments = await _gateway_change(call)
    return {"gateway": _gateway_view(await gateway.apply_change(call.platform.runtime_root, action, arguments))}


async def _confirming(call: Call) -> str | None:
    """What a settings change does for the user to confirm; None for an ordinary write or a read."""
    if call.arguments["action"] == "engine":
        await _engine_operator(call)
        from ..v1_domains import engine_settings
        return await engine_settings.impact(None, None, call.arguments.get("engine") or {}, None, {})
    if call.arguments["action"] == "scheduler":
        return await _scheduler_confirming(call)
    if call.arguments["action"] == "llmrec":
        return await _llmrec_confirming(call)
    if call.arguments["action"] == "gateway":
        return await _gateway_confirming(call)
    if call.arguments["action"] == "waits":
        return await _wait_confirming(call)
    if call.arguments["action"] == "knowledge_vault":
        await _vault_operator(call)
        values = await _vault_values(call)
        try:
            config = None if values == {"path": None} else vault.check_config(await vault.with_stored_token(values))
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        before = await vault.settings_view()
        writable = before["writable"]
        before_folders = (", ".join(str(item) for item in writable) if isinstance(writable, (list, tuple))
                          else str(writable or "")) or "无"
        after = {"path": (str(config.path) if config.path else f"obs-srv {config.obs_url}") if config else None,
                 "writable": list(config.writable) if config else [],
                 "rules_file": config.rules_file if config else None}
        before_obs = before.get("backend") == vault.OBS_SRV
        before_place = before["path"] or (f"obs-srv {before.get('obs_srv_url')}" if before_obs and before.get("obs_srv_url") else None)
        after_obs = bool(config and config.backend == vault.OBS_SRV)
        manager_read = bool(config and config.manager_read)
        return "\n".join([
            "要修改知识库设置吗？",
            f"- 目录：{before_place or '未配置'} → {after['path'] or '未配置'}",
            *([f"- 根目录：{_root_words(before.get('obs_srv_root'), before_obs)} → "
               f"{_root_words(config.root if config else None, after_obs)}"] if before_obs or after_obs else []),
            *(["- 范围：整个知识库（含个人区域）"] if config and config.whole_vault else []),
            f"- 可写目录：{before_folders} → {', '.join(after['writable']) or '无'}",
            f"- 规则文件：{before['rules_file'] or '无'} → {after['rules_file'] or '无'}",
            *([f"- 画像文件：{before.get('profile_source', vault.DEFAULT_PROFILE_SOURCE)} → "
               f"{config.profile_source if config else vault.DEFAULT_PROFILE_SOURCE}"]
              if config and (config.profile_source != vault.DEFAULT_PROFILE_SOURCE
                             or before.get('profile_source', vault.DEFAULT_PROFILE_SOURCE) != config.profile_source)
              else []),
            *([f"- 管家在你自己的聊天里读笔记：{'是' if before.get('manager_read') else '否'} → "
               f"{'是' if manager_read else '否'}"] if manager_read or before.get("manager_read") else []),
            "开着知识库的项目里，任务的 agent 可以读这个目录里的全部笔记，并直接写入可写目录（每次写入是一次 git 提交）。",
            *(["Looper 将能读取整个知识库，包括个人区域。"] if config and config.whole_vault else []),
            *(["默认管家可以在控制台和你本人的私聊里搜索、读取这些笔记（只读），群聊里没有这个工具。"] if manager_read else []),
        ])
    if call.arguments["action"] != "set":
        return None
    place = await _place(call.arguments)
    values = _values(call.arguments)
    data = await _layer_data(place, values)
    from .. import env_guard

    # Refused before anyone is asked to confirm.
    await answered(env_guard.layer_data(call.turn.client_id is not None, data, place.layer, place.role,
                                        place.project_id))
    checked = _checked(place, data)
    layers = await _layers(place)
    raises = _raises_a_cap(place, layers, checked)
    env_asks = False
    env_before: dict[str, str | None] = {}
    env_after: dict[str, str | None] = {}
    by_model = "env" in checked and not _direct(call.turn)
    if by_model:
        env_before = dict(layers.get((place.layer, place.role), EMPTY_LAYER).env)
        env_after = {entry["key"]: entry["value"] for entry in checked["env"]}
        call.confirmation["env_binding"] = _env_binding(place, env_before)
        env_asks = any(name not in ENV_NAMES_WITHOUT_CONFIRMATION for name in _env_changed(env_before, env_after))
        if env_asks:
            await _env_speaker(call.turn)
    now = layers.get((place.layer, place.role), EMPTY_LAYER).view()
    prompts = {name: prompt_fields.Change(FIELD_WORDS[name], place.words, now[name] or "", checked[name] or "")
               for name in _PROMPT_FIELDS
               if call.outside and name in checked and (checked[name] or "") != (now[name] or "")}
    if (place.layer is not Layer.SYSTEM and "max_concurrency" not in checked and not raises and not prompts
            and not env_asks):
        return None
    if prompts and place.project_id is not None:
        call.confirmation["project_id"] = place.project_id
    profiles = {row["id"]: row["name"] for row in await db_profiles.list_profiles()}
    lines = [f"要修改{place.words}吗？"]
    for name, value in checked.items():
        if name in prompts:
            continue  # shown below, masked and quoted
        if name == "env" and by_model:
            lines.extend(_env_lines(place, env_before, env_after))
        elif name == "max_concurrency" and place.role is not None:
            after = _after(layers, place, checked)
            lines.append(f"- {FIELD_WORDS[name]}（{COUNTS[place.role]}）："
                         f"{shown(default_concurrency(place.role, layers).view())} → "
                         f"{shown(default_concurrency(place.role, after).view())}")
        else:
            lines.append(f"- {FIELD_WORDS[name]}：{_shown_value(name, now[name], profiles)} → "
                         f"{_shown_value(name, value, profiles)}")
    if "timeout_seconds" in values:
        lines.append(f"- {FIELD_WORDS['timeout_seconds']}：{await _timeout(place)} 秒 → {values['timeout_seconds']} 秒")
    if raises:
        lines.append("这会提高（或取消）运行的花费上限。")
    if "max_concurrency" in checked:
        lines.append(LIMIT_NOTE)
    if prompts:
        # The quoted texts first: nothing another value holds comes before them.
        call.confirmation[prompt_fields.QUOTES] = True
        lines.insert(0, await prompt_fields.confirmation(prompts.values(), call.outside))
    return "\n".join(lines)


# The environment variable names a model's call may set, change or remove without the operator confirming it.
# Every other name asks first, so none is listed until there is a reason for one.
ENV_NAMES_WITHOUT_CONFIRMATION: frozenset[str] = frozenset()

_ENV_CHANGED = ("the layer or its environment changed since this call was checked: nothing was written; read it "
                "again and repeat the call")

# These only choose the warnings a confirmation carries; whether it asks is decided by the list above.
_CODE_NAMES = frozenset({
    "PATH", "SHELL", "HOME", "ZDOTDIR", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "BASH_ENV", "ENV",
    "NODE_OPTIONS", "NODE_PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "PERL5LIB",
    "PERL5OPT", "RUBYLIB", "RUBYOPT", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "GIT_EXEC_PATH",
    "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXTERNAL_DIFF", "GIT_ASKPASS", "SSH_ASKPASS", "SUDO_ASKPASS", "EDITOR",
    "VISUAL", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "PAGER", "GIT_PAGER", "MANPAGER", "LESSOPEN", "LESSCLOSE",
    "BROWSER", "PROMPT_COMMAND", "GIT_TEMPLATE_DIR", "GCONV_PATH", "CLASSPATH", "GOFLAGS", "RUSTC_WRAPPER",
    "NPM_CONFIG_SCRIPT_SHELL", "CLAUDE_CODE_SHELL"})
_CODE_PREFIXES = ("LD_", "DYLD_", "GIT_CONFIG")
_TRAFFIC_NAMES = frozenset({
    "NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE", "AWS_CA_BUNDLE", "GIT_SSL_CAINFO", "GIT_SSL_NO_VERIFY", "SSLKEYLOGFILE", "GOPROXY", "GOSUMDB",
    "NPM_CONFIG_REGISTRY", "PIP_TRUSTED_HOST", "UV_DEFAULT_INDEX", "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX"})
_TRAFFIC_SUFFIXES = ("_URL", "_PROXY", "_ENDPOINT", "_API_BASE", "_HOST")
# Only variables with one of these name endings (any case) may show a host in the confirmation; every other value is
# shown by its length alone.
ADDRESS_NAME_SUFFIXES = ("_URL", "_URI", "_HOST", "_ENDPOINT", "_API_BASE", "_PROXY")
_ADDRESS = re.compile(r"(?P<host>[^/:\s]+|\[[0-9A-Fa-f:.]{2,45}\])"
                      r"(?::(?P<port>[0-9]{1,5}))?(?:/\S*)?")
_DNS_LABEL = re.compile(r"[A-Za-z0-9-]{1,63}")
_QUOTE_BREAKERS = frozenset('`"\\<>')


def _env_kinds(names: list[str]) -> tuple[list[str], list[str]]:
    """Which of ``names`` change what program runs or what code loads, and which may redirect traffic."""
    return ([n for n in names if n in _CODE_NAMES or n.startswith(_CODE_PREFIXES)],
            [n for n in names if n.upper() in _TRAFFIC_NAMES or n.upper().endswith(_TRAFFIC_SUFFIXES)])


def _direct(turn: Turn) -> bool:
    """An ``/api/v1`` call with the operator's own token: the operator writing, not a model's call."""
    return turn.channel == API_CHANNEL and turn.client_id is None


def _env_changed(before: Mapping[str, str | None], after: Mapping[str, str | None]) -> list[str]:
    """The names the call sets, changes or removes."""
    return [name for name in {**before, **after} if name not in before or name not in after
            or before[name] != after[name]]


def _env_binding(place: _Place, before: Mapping[str, str | None]) -> dict[str, Any]:
    """Which layer a confirmation is about, and the environment its changes were shown against."""
    stored = json.dumps(sorted(before.items()), ensure_ascii=False)
    return {"layer": [place.layer.value, place.role.value if place.role else None, place.project_id],
            "env_sha256": hashlib.sha256(stored.encode("utf-8", "surrogatepass")).hexdigest()}


def _quoted(text: str) -> str:
    """Part of a value as a confirmation quotes it: printable ASCII in a code span, everything else (what could end
    the span, start markup or a new line, or pass for other characters) written as its ``\\uXXXX``."""
    escaped = "".join(char if " " <= char <= "~" and char not in _QUOTE_BREAKERS
                      else f"\\u{ord(char):04x}" if ord(char) <= 0xFFFF else f"\\U{ord(char):08x}" for char in text)
    return f"`{escaped}`"


def _is_address_name(name: str) -> bool:
    return name.upper().endswith(ADDRESS_NAME_SUFFIXES)


def _host_ok(host: str) -> bool:
    """Whether ``host`` is a DNS name, an IPv4 address or a bracketed IPv6 address that is safe to show. Host names
    are case-insensitive: a label that mixes upper-case letters, lower-case letters and digits is a token, not a name."""
    if host.startswith("["):
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return False
        return True
    try:
        ipaddress.IPv4Address(host)
        return True
    except ValueError:
        pass
    labels = host.rstrip(".").split(".")
    return (len(host) <= 253 and all(_DNS_LABEL.fullmatch(label) for label in labels)
            and not any(re.search("[A-Z]", label) and re.search("[a-z]", label) and re.search("[0-9]", label)
                        for label in labels))


def _env_address(value: str) -> str | None:
    """The scheme, host and port of ``value`` (everything up to its last ``@`` dropped, nothing after the host's
    port shown), or None unless it strictly parses as ``[scheme://]host[:port][/path]`` and no ``/``, ``?`` or ``#``
    comes before that ``@``."""
    if "\\" in value or re.search(r"\s", value):
        return None
    scheme = re.match(r"[A-Za-z][A-Za-z0-9+.-]{0,15}://", value)
    rest = value[scheme.end():] if scheme else value
    userinfo, at, tail = rest.rpartition("@")
    if at and re.search(r"[/?#]", userinfo):
        return None  # the "@" is not inside the authority: which host the program uses is unclear, so show none
    match = _ADDRESS.fullmatch(tail)
    if match is None or not _host_ok(match["host"]):
        return None
    shown = f"{scheme[0] if scheme else ''}{match['host']}{':' + match['port'] if match['port'] else ''}"
    return shown if redact(mask_secrets(shown)) == shown else None


def _env_value(name: str, value: str) -> str:
    """A new value as the confirmation describes it: its length, and for an address variable its scheme, host and
    port when they strictly parse. Nothing else of the value is shown."""
    words = f"新值长度 {len(value)}"
    if _is_address_name(name):
        address = _env_address(value)
        words += (f"，地址 {_quoted(address)}（其余部分已打码）" if address is not None
                  else "，地址写法不常规，不显示（无法确定程序实际连接哪个主机）")
    if any(not " " <= char <= "~" for char in value):
        words += "（含可打印 ASCII 之外的字符）"
    return words


def _env_lines(place: _Place, before: Mapping[str, str | None], after: Mapping[str, str | None]) -> list[str]:
    """Each variable the call changes, as the user is shown it before confirming."""
    names = _env_changed(before, after)
    if not names:
        return [f"- {FIELD_WORDS['env']}：没有变化"]
    lines = []
    for name in names:
        if name not in after:
            lines.append(f"- [{place.words}] 移除 {name}（这一层不再设置它）")
        elif after[name] is None:
            lines.append(f"- [{place.words}] 取消继承 {name}（运行时不带这个变量）")
        else:
            lines.append(f"- [{place.words}] 设置 {name}：{_env_value(name, after[name])}")
    code, traffic = _env_kinds(names)
    if code:
        lines.append(f"⚠️ 改变运行哪个程序或加载哪些代码：{', '.join(code)}")
    if traffic:
        lines.append(f"⚠️ 可能改变模型请求和凭据的去向（流量重定向）：{', '.join(traffic)}")
    return lines


def _values(arguments: Mapping[str, Any]) -> dict[str, Any]:
    values = arguments.get("values")
    if not values:
        raise OpError(ErrorCode.INVALID, "values: give at least one setting to change (null clears it)")
    return dict(values)


def _root_words(root: Any, obs_srv: bool) -> str:
    return (root or "无（整个知识库）") if obs_srv else "无"


def _root_value(raw: Any) -> Any:
    """A requested obs_srv_root as the setting would keep it: None for unset, the trimmed folder otherwise."""
    if raw is None or raw == "":
        return None
    return raw.strip().rstrip("/") if isinstance(raw, str) else raw


async def _vault_values(call: Call) -> dict[str, Any]:
    values = call.arguments.get("knowledge_vault")
    if not isinstance(values, Mapping) or not values:
        raise OpError(ErrorCode.INVALID, "knowledge_vault: give a nonempty settings object ({\"path\": null} clears it)")
    if not _direct(call.turn):
        await _vault_connection_guard(values)  # before any field is read or merged
    if values.get("obs_srv_token") and call.turn.channel != API_CHANNEL:
        # A conversation's arguments reach the transcript: the token is set in the dashboard, or by a token file.
        raise OpError(ErrorCode.INVALID, "obs_srv_token cannot be set from a conversation: use obs_srv_token_file, "
                                         "or set the token in the dashboard's knowledge vault settings")
    return dict(values)


async def _vault_connection_guard(values: Mapping[str, Any]) -> None:
    """With obs-srv stored, or a request that would turn it on, the whole knowledge-vault update (or clear) is
    refused for a model-driven or client-app call before any field is merged: the connection decides which notes the
    stored key reads and where it is sent, and a partial update would have to be compared field by field."""
    stored = await vault.stored_connection()
    if stored is not None or values.get("backend") == vault.OBS_SRV:
        raise OpError(ErrorCode.FORBIDDEN, "with the obs-srv backend the knowledge vault settings cannot be changed "
                                           "from a conversation or by a client app: change the knowledge vault from "
                                           "the console or with the operator token")


async def _vault_operator(call: Call) -> None:
    from .service import operator_call

    if call.turn.group or not await operator_call(call.turn):
        raise OpError(ErrorCode.FORBIDDEN, "knowledge vault settings are operator-only")


async def _env_speaker(turn: Turn) -> None:
    """Refuse an environment change whose speaker is not the operator: it is not offered for confirmation."""
    from .service import _OperatorOnly, _not_operator

    if turn.client_id is not None or _not_operator(turn):
        raise _OperatorOnly(turn)


async def _timeout(place: _Place) -> int | None:
    config = await db_roles.get_config(place.role.value) if place.role else None
    return config["timeout_seconds"] if config else None


async def _read(place: _Place) -> dict[str, Any]:
    """The settings view the dashboard reads for the place: Settings → Roles', or the project's Settings tab's."""
    if place.project_id is None:
        return await answered(agent_settings.settings_view())
    return await answered(agent_settings.project_settings_view(place.project_id))


async def _write(place: _Place, data: dict[str, Any],
                 expected_env: Mapping[str, str | None] | None = None, *,
                 profile_chosen_by: str | None = None) -> dict[str, Any]:
    """Set the place's layer as the dashboard does; the view it answers with (as ``_read``). With ``expected_env``,
    only while the layer's environment is that one (``db_layers.EnvChanged`` otherwise)."""
    provenance = {"profile_chosen_by": profile_chosen_by} if profile_chosen_by else {}
    if place.layer is Layer.SYSTEM:
        return await answered(agent_settings.update_system(data, expected_env=expected_env, **provenance))
    if place.layer is Layer.ROLE:
        return await answered(agent_settings.update_role(place.role.value if place.role else "", data,
                                                         expected_env=expected_env, **provenance))
    return await answered(agent_settings.update_project(place.project_id or "", data,
                                                        role=place.role.value if place.role else None,
                                                        expected_env=expected_env, **provenance))


def _own(place: _Place, view: Mapping[str, Any]) -> dict[str, Any]:
    """The place's own layer values in a settings view (``LayerValues.view``)."""
    if place.role is not None:
        return view["roles"][place.role.value]["values"]
    return view["system" if place.layer is Layer.SYSTEM else "project"]["values"]



async def _manager_session(profiles: Mapping[str, str], manager_id: str) -> dict[str, Any] | None:
    """The Manager session's own Agent Profile choice (``/profile``), as ``{"selected": {...} | null}``; None when
    it cannot be read (a warning, never a failure)."""
    try:
        session = await db_agent_sessions.get_session(manager_id)
    except Exception:
        logger.warning("could not read the Manager session's profile choice", exc_info=True)
        return None
    chosen = session["selected_profile_id"] if session else None
    return {"selected": None if chosen is None else {"profile_id": chosen, "name": profiles.get(chosen, chosen)}}


async def _set(call: Call) -> dict[str, Any]:
    place = await _place(call.arguments, call.confirmation.get("project_id"))
    values = _values(call.arguments)
    from .. import env_guard

    data = await answered(env_guard.layer_data(call.turn.client_id is not None, await _layer_data(place, values),
                                               place.layer, place.role, place.project_id))
    profile_chosen_by = None
    if (profile_id := data.get("profile_id")) is not None and call.turn.channel != API_CHANNEL:
        from ..mode_selection import check_manager_choices

        await check_manager_choices(call.turn, {role.value: profile_id for role in place.affected})
        profile_chosen_by = "role"
    profiles = {row["id"]: row["name"] for row in await db_profiles.list_profiles()}
    before = _own(place, await _read(place))
    expected_env: dict[str, str | None] | None = None
    if "env" in data and not _direct(call.turn):
        # What was checked (and confirmed) is this layer with this environment: anything else writes nothing.
        expected_env = {entry["key"]: entry["value"] for entry in before["env"]}
        if call.confirmation.get("env_binding") != _env_binding(place, expected_env):
            raise OpError(ErrorCode.CONFLICT, _ENV_CHANGED)
    timeout_before = await _timeout(place)
    try:
        # The write compares the environment again in its own transaction: a change since the read above wins.
        view = await _write(place, data, expected_env, **({"profile_chosen_by": profile_chosen_by}
                            if profile_chosen_by else {})) if data else None
    except db_layers.EnvChanged:
        raise OpError(ErrorCode.CONFLICT, _ENV_CHANGED) from None
    if "timeout_seconds" in values and place.role is not None:
        if await db_roles.set_config(place.role.value, {"timeout_seconds": values["timeout_seconds"] or 0}) is None:
            raise OpError(ErrorCode.NOT_FOUND, f"role {place.role.value!r} has no configuration")
    if "max_concurrency" in data:
        await recheck_limits(call.platform.worker_pool)
    view = view or await _read(place)
    after = _own(place, view)
    changes = [{"setting": name, "before": _shown_value(name, before[name], profiles),
                "after": _shown_value(name, after[name], profiles)} for name in data]
    if "timeout_seconds" in values:
        changes.append({"setting": "timeout_seconds", "before": timeout_before, "after": await _timeout(place)})
    answer = {"layer": place.name, "changes": changes,
              "effective": {role.value: _effective(view["roles"][role.value]["effective"]) for role in place.roles},
              **processor_provider_notice.carried(view)}
    call.turn.blocks.extend(processor_provider_notice.fact_lines(answer))
    if place.layer is Layer.ROLE and place.role is AgentType.MANAGER and place.project_id is None:
        if (session := await _manager_session(profiles, call.manager_id)) is not None:
            answer["manager_session"] = session
            if session["selected"] is not None and "profile_id" in data:
                answer["note"] = ("the Manager's current session keeps its own profile (chosen with /profile); "
                                  "this setting applies from its next session")
    return answer


# --- Reading them ---


def _layer_set(values: Mapping[str, Any], profiles: Mapping[str, str]) -> dict[str, Any]:
    """What one layer sets itself (``LayerValues.view``), the rest left out."""
    return {name: _shown_value(name, value, profiles) for name, value in values.items() if value not in (None, [])}


def _effective(view: Mapping[str, Any]) -> dict[str, Any]:
    """What applies to a role (a settings view's ``effective``), each with the layer it comes from."""
    effective: dict[str, Any] = {
        "profile": {"value": view["profile"]["value"]["name"], "source": view["profile"]["source"]},
        "harness_prompt": {"source": view["harness_prompt"]["source"], "chars": len(view["harness_prompt"]["value"])},
        "env": {entry["key"]: entry["value"] for entry in view["env"]},
        "run_budget_usd": view["run_budget_usd"],
    }
    if "max_concurrency" in view:
        effective["max_concurrency"] = view["max_concurrency"]
    return effective


# A files vault keeps the path the Manager already sees. obs-srv has no path: show the
# backend, URL and scope (a root folder, or the whole vault). Never the token, its file, admin URL or probe.
_MANAGER_VAULT_KEYS = ("configured", "path", "writable", "rules_file", "problem")
_MANAGER_OBS_SRV_KEYS = ("configured", "backend", "obs_srv_url", "obs_srv_root", "obs_srv_scope",
                         "writable", "rules_file", "problem")
_MANAGER_VAULT_HIDDEN = ("obs_srv_token", "token", "token_configured", "obs_srv_token_file", "obs_srv_vault",
                         "obs_srv_admin_url", "probe")


def _knowledge_vault_for_manager(view: Mapping[str, Any]) -> dict[str, Any]:
    """The vault slice of the Manager's settings view. obs-srv shows the backend, URL and scope."""
    keys = _MANAGER_OBS_SRV_KEYS if view.get("backend") == vault.OBS_SRV else _MANAGER_VAULT_KEYS
    shown = {key: view[key] for key in keys if key in view}
    for name in _MANAGER_VAULT_HIDDEN:
        shown.pop(name, None)
    return shown


async def _view(call: Call) -> dict[str, Any]:
    from ..v1_domains import gateway

    profiles = {row["id"]: row["name"] for row in await db_profiles.list_profiles()}
    if call.arguments.get("project") is None:
        view = await _read(_Place(Layer.SYSTEM, None, None))
        timeouts = {c["role"]: c["timeout_seconds"] for c in await db_roles.list_configs()}
        scheduler = await scheduler_settings.settings_view()
        vault_view = await vault.settings_view()
        answer = {"scheduler": {name: _scheduler_shown(entry, days=name == "run_retention_days",
                                    unit={"session_context_max_tokens": "tokens"}.get(name))
                                for name, entry in scheduler.items()},
                "waits": await waits.settings_view(),
                "llmrec": await llmrec_settings.settings_view(),
                "gateway": _gateway_view(await gateway.settings(call.platform.runtime_root)),
                "shared_defaults": _layer_set(view["system"]["values"], profiles),
                "roles": {role: {"set": _layer_set(entry["values"], profiles),
                                 "effective": _effective(entry["effective"]), "timeout_seconds": timeouts.get(role)}
                          for role, entry in view["roles"].items() if role in _TOOL_ROLES},
                "knowledge_vault": _knowledge_vault_for_manager(vault_view)}
        if call.arguments.get("role") == AgentType.MANAGER.value and (session := await _manager_session(profiles, call.manager_id)):
            answer["manager_session"] = session
        from ..failures import FailureTyping, typing_mode
        from .service import operator_call
        if await typing_mode() is FailureTyping.ACT and not call.turn.group and await operator_call(call.turn):
            from ..v1_domains import engine_settings
            answer["engine"] = await engine_settings.settings()
        return answer
    project = await project_named(call.arguments["project"])
    view = await _read(_Place(Layer.PROJECT, None, project))
    allowed = await answered(projects.allowed_profiles_view(project["id"]))
    return {"project": project["name"], "project_layer": _layer_set(view["project"]["values"], profiles),
            "roles": {role: {"set": _layer_set(entry["values"], profiles), "effective": _effective(entry["effective"])}
                      for role, entry in view["roles"].items() if role in _TOOL_ROLES},
            "allowed_profiles": [p["name"] for p in allowed["profiles"]],
            "allowed_profiles_note": None if allowed["profiles"] else "empty: Planners may choose any profile"}


def _on_list(entry: Mapping[str, Any], names: list[str]) -> bool:
    return any(entry["profile_id"] == name or entry["name"].casefold() == name.strip().casefold() for name in names)


async def _allowed(call: Call) -> dict[str, Any]:
    """Add profiles to a project's allowed list and remove some, then set the whole list as its Settings tab does
    (which checks each one); a profile to remove that is not on it is refused, and nothing changes."""
    add, remove = list(call.arguments.get("add") or ()), list(call.arguments.get("remove") or ())
    if call.arguments.get("project") is None or not add and not remove:
        raise OpError(ErrorCode.INVALID, "project, and add or remove (profile ids or names), are required for action "
                                         "allowed_profiles")
    project = await project_named(call.arguments["project"])
    before = (await answered(projects.allowed_profiles_view(project["id"])))["profiles"]
    if missing := [name for name in remove if not any(_on_list(entry, [name]) for entry in before)]:
        listed = ", ".join(entry["name"] for entry in before) or "none"
        raise OpError(ErrorCode.NOT_FOUND, f"remove: {missing[0]!r} is not on the list of project "
                                           f"{project['name']!r} (it has: {listed})")
    kept = [entry["profile_id"] for entry in before if not _on_list(entry, remove)]
    after = await answered(projects.set_allowed_profiles(project["id"], {"profile_ids": [*kept, *add]}))
    return {"project": project["name"], "before": [entry["name"] for entry in before],
            "allowed_profiles": after["profiles"],
            "note": ("the project's Planners may choose these for their tasks' Workers and Reviewers" if after["profiles"]
                     else "the list is empty: the project's Planners may choose any profile")}


async def _settings(call: Call) -> dict[str, Any]:
    action = call.arguments["action"]
    if action == "engine":
        await _engine_operator(call)
        from types import SimpleNamespace
        from ..v1_domains import engine_settings
        fields = call.arguments.get("engine")
        if not isinstance(fields, Mapping) or "failure_typing" not in fields:
            raise OpError(ErrorCode.INVALID, "engine.failure_typing is required")
        operation = next(op for op in engine_settings.OPERATIONS if op.operation_id == "engine_settings.update")
        return await engine_settings.run(None, operation, fields, SimpleNamespace(kind="operator"), {})
    if action == "view":
        return await _view(call)
    if action == "allowed_profiles":
        return await _allowed(call)
    if action == "scheduler":
        return await _scheduler_set(call)
    if action == "llmrec":
        return await _llmrec_set(call)
    if action == "gateway":
        return await _gateway_set(call)
    if action == "waits":
        return await _wait_set(call)
    if action == "knowledge_vault":
        await _vault_operator(call)
        return {"knowledge_vault": await answered(vault.update_settings(await _vault_values(call)))}
    return await _set(call)


TOOLS: tuple[Tool, ...] = (
    Tool(
        name="looper_settings",
        description="Settings agents inherit, a later layer winning: shared defaults → role → project → role in "
                    "project. view (with project: its layers and allowed profiles) includes the gateway "
                    "(enabled, port, aliases; no key); set values on one layer (no role "
                    "nor project: shared defaults); allowed_profiles: add or remove the profiles a project's Planners "
                    "may choose (an empty list: they may choose any profile); scheduler: the schedules' system settings (the user "
                    "confirms them first); llmrec: recording retention_days (1–90, default 7) and "
                    "max_total_mb (256–65536 MiB, default 2048), read by view and changed after confirmation; "
                    "gateway: change the local gateway (enabled, port, alias_set, alias_delete); "
                    "each change needs the user's confirmation; to read it use view. "
                    "Gateway key reveal and rotation are dashboard-only; "
                    "waits: system limits for wait steps (the user confirms first). "
                    "knowledge_vault: the notes folder agents read in projects that turn it on, and "
                    "the folders they may write (the user confirms first). The user confirms shared defaults, limits and "
                    "higher spend caps first. Model and "
                    "effort are the profile's. The Manager's current session may run its own profile (/profile).",
        schema={
            "type": "object", "required": ["action"], "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["view", "set", "allowed_profiles", "scheduler", "waits",
                                                      "knowledge_vault", "llmrec", "gateway"]},
                "gateway": {"type": "object", "additionalProperties": False,
                            "description": "gateway: enabled and/or port, or one alias_set, or one alias_delete. "
                                           "All writes require confirmation; no key operations.",
                            "properties": {
                                "enabled": {"type": "boolean"}, "port": {"type": "integer"},
                                "alias_set": {"type": "object", "additionalProperties": False,
                                              "required": ["alias", "model_id"],
                                              "properties": {"alias": {"type": "string"},
                                                             "model_id": {"type": "string"}}},
                                "alias_delete": {"type": "string"}}},
                "llmrec": {"type": "object", "additionalProperties": False,
                           "description": "llmrec: recording retention limits only; null restores the built-in.",
                           "properties": {"retention_days": {"type": ["integer", "null"], "minimum": 1, "maximum": 90},
                                          "max_total_mb": {"type": ["number", "null"], "minimum": 256, "maximum": 65536}}},
                "waits": {"type": "object", "description": "waits: max_wait_seconds (longest wait step), "
                          "min_check_seconds (least gap between checks); null restores the built-in default."},
                "knowledge_vault": {"type": "object", "description": "knowledge_vault: path (absolute), writable "
                                    "(folders in it), rules_file; {\"path\": null} turns it off."},
                "project": {"type": "string", "minLength": 1, "description": "The project's name."},
                "role": {"type": "string", "enum": list(_TOOL_ROLES)},
                "values": {
                    "type": "object", "description": "set: what to change; null inherits.",
                    "properties": {
                        "profile": {"type": "string", "description": "An Agent Profile's id or name."},
                        "harness_prompt": {"type": "string"},
                        "env": {"type": "object", "description": "The layer's whole {NAME: value}; a null value "
                                                                 "unsets an inherited one."},
                        "run_budget_usd": {"type": "number", "description": "Each run's spend cap."},
                        "max_concurrency": {"type": "integer", "minimum": 1, "maximum": CONCURRENCY_MAX,
                                            "description": "Role worker or reviewer, no project: how many of "
                                                           "each task's Workers or Reviewers run at once when the "
                                                           "task sets none."},
                        "timeout_seconds": {"type": "integer", "minimum": 0, "maximum": TIMEOUT_MAX_SECONDS,
                                            "description": "With role, no project; 0: none."},
                        "boundaries": {"type": "string", "description": "Shared defaults only: what every run of "
                                                                        "a role a task's Planner defines ends with."},
                    },
                },
                "scheduler": {"type": "object", "description": "scheduler: min_interval_seconds (schedules' least "
                                                              "gap), run_timeout_seconds (default), run_retention_days "
                                                              "(days a finished schedule run is kept; each schedule "
                                                              "keeps its newest 100); null: built-in."},
                "add": {"type": "array", "items": {"type": "string"}, "description": "allowed_profiles: profile ids or names."},
                "remove": {"type": "array", "items": {"type": "string"}, "description": "allowed_profiles: as add."},
            },
        },
        risk=Risk.WRITE, run=_settings, escalate=_confirming, read_actions=frozenset({"view"}),
    ),
)


async def _engine_operator(call: Call) -> None:
    from ..failures import FailureTyping, typing_mode
    from .service import operator_call
    if await typing_mode() is not FailureTyping.ACT:
        raise OpError(ErrorCode.CONFLICT, "engine settings in the Manager are available only while act is enabled")
    if call.turn.group or not await operator_call(call.turn):
        raise OpError(ErrorCode.FORBIDDEN, "engine settings are operator-only")


@cache
def engine_tool() -> Tool:
    """A separate catalog value leaves the default-off definition byte-for-byte intact."""
    from copy import deepcopy
    from dataclasses import replace
    original = TOOLS[0]
    schema = deepcopy(original.schema)
    schema["properties"]["action"]["enum"].append("engine")
    schema["properties"]["engine"] = {
        "type": "object", "additionalProperties": False, "required": ["failure_typing"],
        "properties": {"failure_typing": {"type": ["string", "null"], "enum": ["off", "record", "act", None]}}}
    return replace(original, description=original.description +
        " engine: operator-only failure_typing (off, record, act, or null for built-in record); view includes engine. "
        "Every engine change requires confirmation and leaving act drains failure waits to the Planner.", schema=schema)
