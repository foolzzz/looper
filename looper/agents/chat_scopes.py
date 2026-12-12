"""Typed chat capabilities, resolution and launch authority: pure code with no I/O."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from enum import StrEnum
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any, ClassVar

from .operator_identity import is_operator_sender

FULL, LEGACY, CHAT_ONLY = "full", "legacy", "chat_only"
TASK_READER, TASK_ENTRY = "task_reader", "task_entry"
SHELL_SETS = frozenset({FULL, LEGACY})


class CapabilityKind(StrEnum):
    CHAT = "chat"
    TASKS = "tasks"
    SCHEDULES = "schedules"
    FILES_READ = "files.read"
    VAULT_READ = "vault.read"
    SKILLS = "skills"
    MCP = "mcp"
    SHELL = "shell"


class TaskAction(StrEnum):
    READ = "read"
    CREATE = "create"
    INSTRUCT = "instruct"
    START = "start"
    STOP = "stop"
    RESTART = "restart"


class TaskVisibility(StrEnum):
    OWN = "own"
    CHAT = "chat"
    PROJECT = "project"


class ScheduleAction(StrEnum):
    READ = "read"
    MANAGE = "manage"


class LaunchMode(StrEnum):
    PLATFORM_TOOLS = "platform_tools"
    RESTRICTED_READ = "restricted_read"
    FULL = "full"


class ScopeAudience(StrEnum):
    OPERATOR = "operator"
    SHARED = "shared"


class PrincipalKind(StrEnum):
    PERSON = "person"
    BOT = "bot"


@dataclass(frozen=True)
class Chat:
    kind: ClassVar[CapabilityKind] = CapabilityKind.CHAT


@dataclass(frozen=True)
class Tasks:
    projects: str | tuple[str, ...]
    actions: frozenset[TaskAction]
    visibility: TaskVisibility
    templates_only: bool
    kind: ClassVar[CapabilityKind] = CapabilityKind.TASKS

    def __post_init__(self) -> None:
        if self.projects != "manager":
            object.__setattr__(self, "projects", tuple(sorted(set(self.projects))))
        object.__setattr__(self, "actions", frozenset(self.actions))


@dataclass(frozen=True)
class Schedules:
    actions: frozenset[ScheduleAction]
    kind: ClassVar[CapabilityKind] = CapabilityKind.SCHEDULES

    def __post_init__(self) -> None:
        object.__setattr__(self, "actions", frozenset(self.actions))


@dataclass(frozen=True)
class FilesRead:
    roots: tuple[str, ...]
    deny: tuple[str, ...]
    required: bool
    kind: ClassVar[CapabilityKind] = CapabilityKind.FILES_READ

    def __post_init__(self) -> None:
        object.__setattr__(self, "roots", tuple(sorted(set(self.roots))))
        object.__setattr__(self, "deny", tuple(sorted(set(self.deny))))


@dataclass(frozen=True)
class VaultRead:
    paths: tuple[str, ...]
    kind: ClassVar[CapabilityKind] = CapabilityKind.VAULT_READ

    def __post_init__(self) -> None:
        object.__setattr__(self, "paths", tuple(sorted(set(self.paths))))


@dataclass(frozen=True)
class Skills:
    ids: tuple[str, ...]
    kind: ClassVar[CapabilityKind] = CapabilityKind.SKILLS

    def __post_init__(self) -> None:
        object.__setattr__(self, "ids", tuple(sorted(set(self.ids))))


@dataclass(frozen=True)
class Mcp:
    servers: tuple[str, ...]
    kind: ClassVar[CapabilityKind] = CapabilityKind.MCP

    def __post_init__(self) -> None:
        object.__setattr__(self, "servers", tuple(sorted(set(self.servers))))


@dataclass(frozen=True)
class Shell:
    kind: ClassVar[CapabilityKind] = CapabilityKind.SHELL


Item = Chat | Tasks | Schedules | FilesRead | VaultRead | Skills | Mcp | Shell
_ITEM_TYPES = {item.kind: item for item in (Chat, Tasks, Schedules, FilesRead, VaultRead, Skills, Mcp, Shell)}


class ScopeUnavailable(Exception):
    """The entire stored set is unusable; never skip an unknown capability."""

    def __init__(self, scope: str, reason: str) -> None:
        self.scope, self.reason = scope, reason
        super().__init__(f"{scope}: {reason}" if scope else reason)


class ScopeInvariantViolation(Exception):
    """Refuse a launch that would break an authority invariant."""


def check_launch(scope: SessionScope | None, launch: Any, *, command: list[str]) -> None:
    """Check the assembled authority before it can reach a resident process."""
    from .agent_settings import Access
    from .library import ItemKind

    if scope is None or scope.mode is LaunchMode.FULL:
        return
    if any("--dangerously-skip-permissions" in arg or "bypassPermissions" in arg for arg in command):
        raise ScopeInvariantViolation("restricted launch bypasses permissions")
    if scope.mode is LaunchMode.PLATFORM_TOOLS:
        if launch.access_level is not Access.PLATFORM_TOOLS:
            raise ScopeInvariantViolation("platform-tools launch has wider access")
        if launch.library.plugin_dirs or any(
            item.kind is not ItemKind.MCP or item.name != "looper" or item.scope != "builtin"
            for item in launch.library.items
        ):
            raise ScopeInvariantViolation("platform-tools launch carries local capabilities")


def capability_of(tool: str, arguments: Mapping[str, Any]) -> str:
    """A refusal's capability label; unknown or future tools never inherit a grant."""
    from .ops.levels import TOOL_LEVELS

    if tool in {"looper_overview", "looper_tasks", "looper_gates", "looper_projects", "looper_chat_tasks"}:
        return "tasks.read"
    if tool == "looper_chat_task_create":
        return "tasks.create"
    if tool == "looper_chat_task_instruct":
        return "tasks.instruct"
    if tool == "looper_chat_task_control":
        action = arguments.get("action")
        return f"tasks.{action}" if action in ("start", "stop", "restart") else "full"
    if tool == "looper_task_create":
        return "tasks.create"
    if tool in {"looper_task_instruct", "looper_task_gate_reply", "looper_task_update"}:
        return "tasks.instruct"
    if tool == "looper_task_control":
        action = arguments.get("action")
        return f"tasks.{action}" if action in ("start", "stop", "restart") else "full"
    if tool == "looper_schedules":
        return "schedules.read" if arguments.get("action") in ("list", "get") else "schedules.manage"
    return "full" if tool in TOOL_LEVELS else "unknown"


def _strings(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(entry, str) for entry in value):
        raise ValueError("expected a list of strings")
    return tuple(sorted(set(value)))


def parse_items(raw: Any, *, scope: str) -> tuple[Item, ...]:
    try:
        if not isinstance(raw, list) or any(not isinstance(row, dict) for row in raw):
            raise ValueError("items must be a list of objects")
        items: dict[CapabilityKind, Item] = {}
        for row in raw:
            kind = CapabilityKind(row.get("kind"))
            cls = _ITEM_TYPES[kind]
            if set(row) != {"kind", *(field.name for field in fields(cls))}:
                raise ValueError(f"{kind}: unknown or missing field")
            if kind in items:
                raise ValueError(f"duplicate kind: {kind}")
            values = {key: value for key, value in row.items() if key != "kind"}
            if kind is CapabilityKind.TASKS:
                if values["projects"] != "manager":
                    values["projects"] = _strings(values["projects"])
                values["actions"] = frozenset(TaskAction(action) for action in _strings(values["actions"]))
                values["visibility"] = TaskVisibility(values["visibility"])
                if type(values["templates_only"]) is not bool:
                    raise ValueError("templates_only must be a boolean")
            elif kind is CapabilityKind.SCHEDULES:
                values["actions"] = frozenset(ScheduleAction(action) for action in _strings(values["actions"]))
            elif kind is CapabilityKind.FILES_READ:
                if values["roots"] != ["chat_attachments"]:
                    raise ValueError("files.read.roots must be exactly [chat_attachments]")
                values["roots"], values["deny"] = _strings(values["roots"]), _strings(values["deny"])
                if type(values["required"]) is not bool:
                    raise ValueError("required must be a boolean")
            elif kind is CapabilityKind.VAULT_READ:
                if values["paths"] != []:
                    raise ValueError("vault.read.paths must be empty")
                values["paths"] = _strings(values["paths"])
            elif kind is CapabilityKind.SKILLS:
                values["ids"] = _strings(values["ids"])
            elif kind is CapabilityKind.MCP:
                values["servers"] = _strings(values["servers"])
            items[kind] = cls(**values)
        if CapabilityKind.CHAT not in items:
            raise ValueError("every set must include chat")
        return tuple(items[kind] for kind in sorted(items))
    except (ValueError, TypeError) as exc:
        raise ScopeUnavailable(scope, str(exc)) from exc


def to_json(items: tuple[Item, ...]) -> list[dict]:
    result = []
    for item in sorted(items, key=lambda item: item.kind):
        values = {"kind": item.kind.value, **asdict(item)}
        result.append({key: sorted(value) if isinstance(value, (tuple, frozenset)) else value
                       for key, value in sorted(values.items())})
    return result


_FULL_ITEMS = (Chat(), Schedules(frozenset(ScheduleAction)), Shell(),
               Tasks("manager", frozenset(TaskAction), TaskVisibility.PROJECT, False))
def _chat_tasks(actions: frozenset[TaskAction]) -> tuple[Item, ...]:
    return (Chat(), Tasks("manager", actions, TaskVisibility.CHAT, False))


BUILTIN_VERSIONS: Mapping[str, tuple[int, tuple[Item, ...]]] = MappingProxyType({
    CHAT_ONLY: (1, (Chat(),)), FULL: (1, _FULL_ITEMS), LEGACY: (1, _FULL_ITEMS),
    TASK_READER: (1, _chat_tasks(frozenset({TaskAction.READ}))),
    TASK_ENTRY: (1, _chat_tasks(frozenset(TaskAction))),
})


@dataclass(frozen=True)
class Ceiling:
    tools: str
    task_scope: str
    project_ids: tuple[str, ...]
    task_policy: str

    @classmethod
    def of(cls, definition: Any) -> Ceiling:
        def value(name: str) -> str:
            field = getattr(definition, name)
            return getattr(field, "value", field)

        return cls(value("tools"), value("task_scope"), tuple(sorted(set(definition.scope_project_ids))),
                   value("task_policy"))


@dataclass(frozen=True)
class Effective:
    items: tuple[Item, ...]
    ceiling: Ceiling


def effective(items: tuple[Item, ...], definition: Any) -> Effective:
    ceiling = Ceiling.of(definition)
    result = []
    for item in items:
        if isinstance(item, Tasks):
            projects = item.projects
            if projects != "manager" and ceiling.task_scope == "projects":
                projects = tuple(sorted(set(projects) & set(ceiling.project_ids)))
                if not projects:
                    continue
            item = replace(item, projects=projects,
                           templates_only=item.templates_only or ceiling.task_policy == "templates_only")
        result.append(item)
    return Effective(tuple(sorted(result, key=lambda item: item.kind)), ceiling)


_VISIBILITY_RANK: Mapping[TaskVisibility, int] = MappingProxyType({
    TaskVisibility.OWN: 0,
    TaskVisibility.CHAT: 1,
    TaskVisibility.PROJECT: 2,
})


def _norm_prefix(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    return str(PurePosixPath(text))


def _is_subpath(child: str, parent: str) -> bool:
    c_norm, p_norm = _norm_prefix(child), _norm_prefix(parent)
    if not c_norm or not p_norm:
        return False
    if c_norm == p_norm:
        return True
    if c_norm.startswith("/") != p_norm.startswith("/"):
        return False
    c_parts = PurePosixPath(c_norm).parts
    p_parts = PurePosixPath(p_norm).parts
    return len(c_parts) >= len(p_parts) and c_parts[:len(p_parts)] == p_parts


def _intersect_prefixes(left: Sequence[str], right: Sequence[str]) -> tuple[str, ...]:
    kept: set[str] = set()
    for a in left:
        a_norm = _norm_prefix(a)
        if not a_norm:
            continue
        for b in right:
            b_norm = _norm_prefix(b)
            if not b_norm:
                continue
            if _is_subpath(a_norm, b_norm):
                kept.add(a_norm)
            elif _is_subpath(b_norm, a_norm):
                kept.add(b_norm)
    return tuple(sorted(kept))


def intersect_capabilities(
    manager_caps: Sequence[Item] | Effective,
    chat_cap: Sequence[Item] | Effective,
    *,
    audience: ScopeAudience = ScopeAudience.SHARED,
) -> tuple[Item, ...]:
    """Intersect a digital employee's capabilities with a chat/principal cap, always taking the stricter bound.

    ``SHELL`` is strictly forbidden for non-operator audiences (``ScopeAudience.SHARED``), even if both inputs
    carry ``Shell()``.
    """
    m_items = manager_caps.items if isinstance(manager_caps, Effective) else manager_caps
    c_items = chat_cap.items if isinstance(chat_cap, Effective) else chat_cap
    by_m: dict[CapabilityKind, Item] = {item.kind: item for item in m_items}
    by_c: dict[CapabilityKind, Item] = {item.kind: item for item in c_items}
    result: list[Item] = []

    if CapabilityKind.CHAT in by_m and CapabilityKind.CHAT in by_c:
        result.append(Chat())

    if CapabilityKind.TASKS in by_m and CapabilityKind.TASKS in by_c:
        m_tasks = by_m[CapabilityKind.TASKS]
        c_tasks = by_c[CapabilityKind.TASKS]
        assert isinstance(m_tasks, Tasks) and isinstance(c_tasks, Tasks)
        actions = m_tasks.actions & c_tasks.actions
        if m_tasks.projects == "manager" and c_tasks.projects == "manager":
            projects: str | tuple[str, ...] = "manager"
        elif m_tasks.projects == "manager":
            projects = tuple(sorted(set(c_tasks.projects)))
        elif c_tasks.projects == "manager":
            projects = tuple(sorted(set(m_tasks.projects)))
        else:
            projects = tuple(sorted(set(m_tasks.projects) & set(c_tasks.projects)))
        if actions and (projects == "manager" or len(projects) > 0):
            visibility = (
                m_tasks.visibility
                if _VISIBILITY_RANK[m_tasks.visibility] <= _VISIBILITY_RANK[c_tasks.visibility]
                else c_tasks.visibility
            )
            result.append(
                Tasks(
                    projects=projects,
                    actions=actions,
                    visibility=visibility,
                    templates_only=m_tasks.templates_only or c_tasks.templates_only,
                )
            )

    if CapabilityKind.SCHEDULES in by_m and CapabilityKind.SCHEDULES in by_c:
        m_sched = by_m[CapabilityKind.SCHEDULES]
        c_sched = by_c[CapabilityKind.SCHEDULES]
        assert isinstance(m_sched, Schedules) and isinstance(c_sched, Schedules)
        actions_s = m_sched.actions & c_sched.actions
        if actions_s:
            result.append(Schedules(actions=actions_s))

    if CapabilityKind.FILES_READ in by_m and CapabilityKind.FILES_READ in by_c:
        m_files = by_m[CapabilityKind.FILES_READ]
        c_files = by_c[CapabilityKind.FILES_READ]
        assert isinstance(m_files, FilesRead) and isinstance(c_files, FilesRead)
        roots = _intersect_prefixes(m_files.roots, c_files.roots)
        if roots:
            deny = tuple(sorted(set(m_files.deny) | set(c_files.deny)))
            result.append(FilesRead(roots=roots, deny=deny, required=m_files.required or c_files.required))

    if CapabilityKind.VAULT_READ in by_m and CapabilityKind.VAULT_READ in by_c:
        m_vault = by_m[CapabilityKind.VAULT_READ]
        c_vault = by_c[CapabilityKind.VAULT_READ]
        assert isinstance(m_vault, VaultRead) and isinstance(c_vault, VaultRead)
        if not m_vault.paths and not c_vault.paths:
            result.append(VaultRead(paths=()))
        else:
            paths = _intersect_prefixes(m_vault.paths, c_vault.paths)
            if paths:
                result.append(VaultRead(paths=paths))

    if CapabilityKind.SKILLS in by_m and CapabilityKind.SKILLS in by_c:
        m_skills = by_m[CapabilityKind.SKILLS]
        c_skills = by_c[CapabilityKind.SKILLS]
        assert isinstance(m_skills, Skills) and isinstance(c_skills, Skills)
        ids = tuple(sorted(set(m_skills.ids) & set(c_skills.ids)))
        if ids:
            result.append(Skills(ids=ids))

    if CapabilityKind.MCP in by_m and CapabilityKind.MCP in by_c:
        m_mcp = by_m[CapabilityKind.MCP]
        c_mcp = by_c[CapabilityKind.MCP]
        assert isinstance(m_mcp, Mcp) and isinstance(c_mcp, Mcp)
        servers = tuple(sorted(set(m_mcp.servers) & set(c_mcp.servers)))
        if servers:
            result.append(Mcp(servers=servers))

    if (
        audience is ScopeAudience.OPERATOR
        and CapabilityKind.SHELL in by_m
        and CapabilityKind.SHELL in by_c
    ):
        result.append(Shell())

    return tuple(sorted(result, key=lambda item: item.kind))


def launch_mode(eff: Effective, supported: frozenset[LaunchMode]) -> tuple[LaunchMode, Effective]:
    if any(isinstance(item, Shell) for item in eff.items):
        return LaunchMode.FULL, eff
    if any(isinstance(item, (Skills, Mcp)) for item in eff.items):
        raise ScopeUnavailable("", "skills and mcp need step 4")
    files = tuple(item for item in eff.items if isinstance(item, FilesRead))
    vault = any(isinstance(item, VaultRead) for item in eff.items)
    if files or vault:
        if LaunchMode.RESTRICTED_READ not in supported and not vault and all(not item.required for item in files):
            return LaunchMode.PLATFORM_TOOLS, replace(eff, items=tuple(item for item in eff.items
                                                                      if not isinstance(item, FilesRead)))
        return LaunchMode.RESTRICTED_READ, eff
    return LaunchMode.PLATFORM_TOOLS, eff


# The chat task tool each granted action lists; an action that no tool serves lists nothing.
_ACTION_TOOLS = {TaskAction.READ: "looper_chat_tasks", TaskAction.CREATE: "looper_chat_task_create",
                 TaskAction.INSTRUCT: "looper_chat_task_instruct", TaskAction.START: "looper_chat_task_control",
                 TaskAction.STOP: "looper_chat_task_control", TaskAction.RESTART: "looper_chat_task_control"}


def tasks_item(eff: Effective) -> Tasks | None:
    return next((item for item in eff.items if isinstance(item, Tasks)), None)


def looper_tools(eff: Effective) -> frozenset[str] | None:
    """The tools a set lists, derived from its granted capabilities; None: every tool (shell sets)."""
    if any(isinstance(item, Shell) for item in eff.items):
        return None
    if any(isinstance(item, Schedules) for item in eff.items):
        raise ScopeUnavailable("", "schedule items without shell are not granted yet")
    tasks = tasks_item(eff)
    return frozenset() if tasks is None else frozenset(_ACTION_TOOLS[action] for action in tasks.actions)


def granted(tasks: Tasks | None, capability: str) -> bool:
    """Whether ``capability`` (a ``capability_of`` label) is among the granted task actions."""
    kind, _, action = capability.partition(".")
    return tasks is not None and kind == "tasks" and action in {a.value for a in tasks.actions}


def fingerprint(*, scope_id: str, version: int, eff: Effective, audience: ScopeAudience,
                inputs_version: int, mode: LaunchMode) -> str:
    payload = {"set": [scope_id, version], "items": to_json(eff.items), "ceiling": asdict(eff.ceiling),
               "audience": audience.value, "inputs": inputs_version, "mode": mode.value}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Override:
    principal_id: str
    kind: PrincipalKind
    scope_id: str


@dataclass(frozen=True)
class ScopeConfig:
    bound: bool
    default_scope: str | None
    legacy_allowed: bool
    overrides: Mapping[str, Override]


@dataclass(frozen=True)
class Resolved:
    scope_id: str
    audience: ScopeAudience
    principal_kind: PrincipalKind
    legacy_allowed: bool

    def __post_init__(self) -> None:
        if self.audience is ScopeAudience.SHARED and self.scope_id == FULL:
            raise ScopeInvariantViolation("shared audience cannot have full scope")
        if self.audience is ScopeAudience.OPERATOR and self.scope_id != FULL:
            raise ScopeInvariantViolation("operator audience requires full scope")
        if self.scope_id == LEGACY and not self.legacy_allowed:
            raise ScopeInvariantViolation("legacy scope requires legacy_allowed")


def resolve_scope(*, sender: str | None, sender_kind: PrincipalKind | None, operator_id: str | None,
                  config: ScopeConfig) -> Resolved:
    kind = sender_kind if sender_kind is not None else PrincipalKind.BOT
    if kind is PrincipalKind.PERSON and is_operator_sender(sender, operator_id):
        return Resolved(FULL, ScopeAudience.OPERATOR, kind, config.legacy_allowed)
    if sender in config.overrides:
        scope = config.overrides[sender].scope_id
        if scope in SHELL_SETS:
            raise ScopeInvariantViolation("an override cannot name full or legacy")
    elif kind is PrincipalKind.BOT and config.default_scope != LEGACY:
        scope = CHAT_ONLY
    else:
        scope = config.default_scope if config.default_scope is not None else CHAT_ONLY
    return Resolved(scope, ScopeAudience.SHARED, kind, config.legacy_allowed)


@dataclass(frozen=True)
class SessionScope:
    resolved: Resolved
    version: int
    effective: Effective
    mode: LaunchMode
    fingerprint: str

    def __post_init__(self) -> None:
        shell = any(isinstance(item, Shell) for item in self.effective.items)
        if shell and self.resolved.scope_id not in SHELL_SETS:
            raise ScopeInvariantViolation("shell is forbidden in this scope")
        if self.mode is LaunchMode.FULL and not (
            (self.resolved.audience is ScopeAudience.OPERATOR and self.resolved.scope_id == FULL)
            or (self.resolved.scope_id == LEGACY and self.resolved.legacy_allowed)
        ):
            raise ScopeInvariantViolation("full launch requires operator full or permitted legacy scope")
        if self.mode is not LaunchMode.FULL and shell:
            raise ScopeInvariantViolation("shell requires full mode")


def session_scope(resolved: Resolved, version: int, raw_items: Any, definition: Any, *,
                  supported: frozenset[LaunchMode], inputs_version: int) -> SessionScope:
    items = parse_items(raw_items, scope=resolved.scope_id)
    try:
        mode, eff = launch_mode(effective(items, definition), supported)
    except ScopeUnavailable as exc:
        raise ScopeUnavailable(resolved.scope_id, exc.reason) from exc
    digest = fingerprint(scope_id=resolved.scope_id, version=version, eff=eff, audience=resolved.audience,
                         inputs_version=inputs_version, mode=mode)
    return SessionScope(resolved, version, eff, mode, digest)


def intersected_session_scope(
    resolved: Resolved,
    *,
    manager_scope_id: str,
    manager_version: int,
    manager_raw_items: Any,
    chat_scope_id: str,
    chat_version: int,
    chat_raw_items: Any,
    definition: Any,
    supported: frozenset[LaunchMode],
    inputs_version: int,
) -> SessionScope:
    """Resolve a global-routed non-operator session scope by intersecting Manager and chat capability sets."""
    if resolved.audience is ScopeAudience.SHARED and (
        manager_scope_id in SHELL_SETS or chat_scope_id in SHELL_SETS
    ):
        raise ScopeInvariantViolation("shared global-routed scope cannot reference full or legacy")
    manager_items = parse_items(manager_raw_items, scope=manager_scope_id)
    chat_items = parse_items(chat_raw_items, scope=chat_scope_id)
    intersected = intersect_capabilities(manager_items, chat_items, audience=resolved.audience)
    try:
        mode, eff = launch_mode(effective(intersected, definition), supported)
    except ScopeUnavailable as exc:
        raise ScopeUnavailable(resolved.scope_id, exc.reason) from exc
    payload = {
        "manager_set": [manager_scope_id, manager_version],
        "chat_set": [chat_scope_id, chat_version],
        "items": to_json(eff.items),
        "ceiling": asdict(eff.ceiling),
        "audience": resolved.audience.value,
        "inputs": inputs_version,
        "mode": mode.value,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    return SessionScope(resolved, max(manager_version, chat_version), eff, mode, digest)


@dataclass(frozen=True)
class Principal:
    audience: ScopeAudience
    kind: PrincipalKind
    scope_id: str
    scope_version: int
