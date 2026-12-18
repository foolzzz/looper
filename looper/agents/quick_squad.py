"""Quick Squad & 3-field ad-hoc custom agent launch and preset storage.

Compiles either a single 3-field custom agent (name + Agent Profile + prompt) or
a 2-6 member Quick Squad into a governed Looper task with ``task_roles`` entries
so the Planner, WorkerPool, Reviewer and AgentRoom execute it under normal
project budgets, review gates and boundaries.

RFC 0001 compliance: built-in templates never pin a model ID, runtime or
provider URL; every optional ``profile_id`` is validated dynamically against the
registered Agent Profiles (and project allowlist when launching).
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..db import projects as db_projects, system_settings as db_settings
from . import profile_registry, projects, task_roles
from .ops import ErrorCode, OpError
from .project_execution import ProjectExecution
from .task_roles import RESERVED_KEYS, ROLE_KEY, RoleError, RoleKind, allowed_profile, check_definition, role_key

logger = logging.getLogger(__name__)

PRESETS_SETTING_KEY = "quick_squad.presets"
MIN_MEMBERS = 1
MAX_MEMBERS = 6
MAX_CUSTOM_PRESETS = 50
MAX_TITLE_CHARS = 200
MAX_GOAL_CHARS = 24_000
MAX_MEMBER_NAME_CHARS = 64
MAX_PRESET_NAME_CHARS = 80
MAX_PRESET_DESC_CHARS = 240
DEFAULT_PRESET_INSTRUCTIONS_MAX = 8_000

_ASCII_SLUG = re.compile(r"[^A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class NormalizedMember:
    role_key: str
    name: str
    kind: RoleKind
    profile_id: str | None
    instructions: str

    def preset_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind.value,
            "profile_id": self.profile_id,
            "instructions": self.instructions,
        }

    def task_role_dict(self) -> dict[str, Any]:
        role_prompt = f"Display name: {self.name}\n\n{self.instructions}"
        return {
            "role_key": self.role_key,
            "kind": self.kind.value,
            "role_prompt": role_prompt,
            "harness": None,
            "profile_id": self.profile_id,
            "items": (),
        }

    def launch_view(self) -> dict[str, Any]:
        return {
            "role_key": self.role_key,
            "name": self.name,
            "kind": self.kind.value,
            "profile_id": self.profile_id,
        }


BUILTIN_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "builtin-fullstack-duo",
        "name": "全栈双人组",
        "description": "前端交互与后端接口并行推进，配合独立质量评审把关契约与回归风险。",
        "builtin": True,
        "updated_at": None,
        "members": [
            {
                "name": "frontend_dev",
                "kind": "work",
                "profile_id": None,
                "instructions": "负责前端页面、组件交互、状态管理与前端自动化测试；修改接口依赖前先在协作室确认契约。",
            },
            {
                "name": "backend_dev",
                "kind": "work",
                "profile_id": None,
                "instructions": "负责后端接口、数据持久化、边界校验与服务端单测；接口变更及时在协作室发布 interface 说明。",
            },
            {
                "name": "qa_reviewer",
                "kind": "review",
                "profile_id": None,
                "instructions": "核对前后端契约一致性、异常处理、边界用例与测试覆盖率，避免仅测 happy path。",
            },
        ],
    },
    {
        "id": "builtin-impl-security-review",
        "name": "实现 + 安全双审",
        "description": "主程落地实现，由安全审计与架构质量双评审分别把关。",
        "builtin": True,
        "updated_at": None,
        "members": [
            {
                "name": "implementer",
                "kind": "work",
                "profile_id": None,
                "instructions": "按需求最小化实现核心功能与回归测试，保持接口清晰、错误处理完备。",
            },
            {
                "name": "security_reviewer",
                "kind": "review",
                "profile_id": None,
                "instructions": "重点审查鉴权边界、输入校验、路径穿越、注入与敏感信息泄露风险。",
            },
            {
                "name": "arch_reviewer",
                "kind": "review",
                "profile_id": None,
                "instructions": "审查模块边界、并发竞争、故障兜底与长期可维护性，拒绝不必要的复杂度。",
            },
        ],
    },
    {
        "id": "builtin-research-build",
        "name": "调研 + 落地双人组",
        "description": "先厘清代码库现状与改动影响面，再精准落地并完成验收。",
        "builtin": True,
        "updated_at": None,
        "members": [
            {
                "name": "researcher",
                "kind": "work",
                "profile_id": None,
                "instructions": "优先梳理现有代码调用链、约束与测试基线，在协作室同步关键结论与接口边界。",
            },
            {
                "name": "builder",
                "kind": "work",
                "profile_id": None,
                "instructions": "基于调研结论最小化完成实现与验证测试，确保改动聚焦且可回滚。",
            },
        ],
    },
)

_BUILTIN_IDS = frozenset(item["id"] for item in BUILTIN_PRESETS)
_BUILTIN_NAMES = frozenset(item["name"].casefold() for item in BUILTIN_PRESETS)


def _derive_role_key(name: str, kind: RoleKind, index: int, used: set[str]) -> str:
    """Turn a human-friendly member name into a unique valid ``task_roles.ROLE_KEY``."""
    trimmed = name.strip()
    if trimmed.casefold() in RESERVED_KEYS:
        raise OpError(
            ErrorCode.INVALID,
            f"member name {trimmed!r} conflicts with a built-in role; choose another name",
            field="members",
        )
    if ROLE_KEY.fullmatch(trimmed):
        base = trimmed
    else:
        cleaned = _ASCII_SLUG.sub("-", trimmed).strip("-_.")
        if cleaned and cleaned[0].isalnum():
            base = cleaned[:28]
        else:
            base = f"{kind.value}-{index}"
        if base.casefold() in RESERVED_KEYS:
            base = f"squad-{base}"[:28]
    candidate = base[:32]
    suffix = 2
    while candidate.casefold() in used or candidate.casefold() in RESERVED_KEYS:
        tag = f"-{suffix}"
        candidate = f"{base[:32 - len(tag)]}{tag}"
        suffix += 1
    try:
        checked = role_key(candidate)
    except RoleError as exc:
        raise OpError(ErrorCode.INVALID, str(exc), field="members") from None
    used.add(checked.casefold())
    return checked


async def _validate_profile(
    profile_id: str | None,
    kind: RoleKind,
    *,
    project_id: str | None,
) -> str | None:
    if profile_id is None:
        return None
    wanted = str(profile_id).strip()
    if not wanted:
        return None
    try:
        if project_id:
            profile = await allowed_profile(project_id, wanted, kind)
            return str(profile["id"])
        await profile_registry.check_selection(wanted, [kind.agent.value])
        return wanted
    except (RoleError, profile_registry.RegistryError) as exc:
        raise OpError(ErrorCode.INVALID, f"profile_id {wanted!r}: {exc}", field="members") from None


async def normalize_members(
    raw_members: Any,
    *,
    project_id: str | None,
    text_limit: int = DEFAULT_PRESET_INSTRUCTIONS_MAX,
) -> list[NormalizedMember]:
    if not isinstance(raw_members, list):
        raise OpError(ErrorCode.INVALID, "members must be a list of 1 to 6 role definitions", field="members")
    if not (MIN_MEMBERS <= len(raw_members) <= MAX_MEMBERS):
        raise OpError(
            ErrorCode.INVALID,
            f"members must contain between {MIN_MEMBERS} and {MAX_MEMBERS} entries (got {len(raw_members)})",
            field="members",
        )
    seen_names: set[str] = set()
    used_keys: set[str] = set()
    normalized: list[NormalizedMember] = []
    for idx, entry in enumerate(raw_members, start=1):
        if not isinstance(entry, Mapping):
            raise OpError(ErrorCode.INVALID, f"member #{idx} must be an object", field="members")
        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise OpError(ErrorCode.INVALID, f"member #{idx}: name is required", field="members")
        name = " ".join(raw_name.split())
        if len(name) > MAX_MEMBER_NAME_CHARS:
            raise OpError(
                ErrorCode.INVALID,
                f"member #{idx}: name must be at most {MAX_MEMBER_NAME_CHARS} characters",
                field="members",
            )
        if name.casefold() in seen_names:
            raise OpError(ErrorCode.INVALID, f"duplicate member name {name!r}", field="members")
        seen_names.add(name.casefold())

        raw_kind = entry.get("kind")
        raw_instructions = entry.get("instructions")
        try:
            kind, prompt, _ = check_definition(raw_kind, raw_instructions, None, text_limit)
        except RoleError as exc:
            raise OpError(ErrorCode.INVALID, f"member {name!r}: {exc}", field="members") from None

        key = _derive_role_key(name, kind, idx, used_keys)
        raw_profile = entry.get("profile_id")
        if raw_profile is not None and not isinstance(raw_profile, str):
            raise OpError(ErrorCode.INVALID, f"member {name!r}: profile_id must be a string or null", field="members")
        profile_id = await _validate_profile(raw_profile, kind, project_id=project_id)
        normalized.append(
            NormalizedMember(
                role_key=key,
                name=name,
                kind=kind,
                profile_id=profile_id,
                instructions=prompt,
            )
        )
    return normalized


def compile_requirement(title: str, goal: str, members: Sequence[NormalizedMember]) -> str:
    """Build the governed task requirement carrying the Quick Squad roster and room guidance."""
    lines = [
        goal.strip(),
        "",
        "## Quick Squad Roster",
        "The operator launched this task with pre-defined custom task roles. Assign steps to these roles "
        "using their role keys below and coordinate interfaces/decisions through the task AgentRoom:",
    ]
    for member in members:
        kind_label = "work role" if member.kind is RoleKind.WORK else "review role"
        brief = " ".join(member.instructions.split())
        if len(brief) > 320:
            brief = brief[:319] + "…"
        lines.append(f"- `{member.role_key}` ({member.name}, {kind_label}): {brief}")
    if any(m.kind is RoleKind.REVIEW for m in members):
        lines.append("")
        lines.append("Attach the defined review role(s) to implementation steps that need specialized review.")
    compiled = "\n".join(lines).strip()
    if len(compiled) > 32_000:
        compiled = compiled[:31_990].rstrip() + "\n…"
    return compiled


def _clone_preset(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(item["id"]),
        "name": str(item["name"]),
        "description": str(item.get("description") or ""),
        "builtin": bool(item.get("builtin", False)),
        "updated_at": item.get("updated_at"),
        "members": [
            {
                "name": str(m["name"]),
                "kind": str(m["kind"]),
                "profile_id": m.get("profile_id") or None,
                "instructions": str(m["instructions"]),
            }
            for m in item.get("members") or ()
        ],
    }


async def _load_custom_presets() -> list[dict[str, Any]]:
    rows = await db_settings.get_settings([PRESETS_SETTING_KEY])
    raw = rows.get(PRESETS_SETTING_KEY)
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("quick_squad.presets contains invalid JSON; treating as empty")
        return []
    if not isinstance(parsed, list):
        return []
    valid: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, Mapping):
            continue
        if not item.get("id") or not item.get("name") or not isinstance(item.get("members"), list):
            continue
        entry = _clone_preset(item)
        entry["builtin"] = False
        valid.append(entry)
    return valid


async def _store_custom_presets(presets: Sequence[Mapping[str, Any]]) -> None:
    payload = json.dumps([_clone_preset({**p, "builtin": False}) for p in presets], ensure_ascii=False)
    await db_settings.put_settings({PRESETS_SETTING_KEY: payload})


async def list_presets() -> list[dict[str, Any]]:
    custom = await _load_custom_presets()
    return [_clone_preset(item) for item in BUILTIN_PRESETS] + custom


def _validate_preset_name(raw_name: Any) -> str:
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise OpError(ErrorCode.INVALID, "preset name is required", field="name")
    name = " ".join(raw_name.split())
    if len(name) > MAX_PRESET_NAME_CHARS:
        raise OpError(
            ErrorCode.INVALID,
            f"preset name must be at most {MAX_PRESET_NAME_CHARS} characters",
            field="name",
        )
    if name.casefold() in _BUILTIN_NAMES:
        raise OpError(
            ErrorCode.INVALID,
            f"preset name {name!r} is reserved by a built-in template; choose another name",
            field="name",
        )
    return name


async def save_preset(
    *,
    name: Any,
    members: Any,
    description: Any = "",
    project_id: str | None = None,
) -> dict[str, Any]:
    checked_name = _validate_preset_name(name)
    desc = " ".join(str(description or "").split())
    if len(desc) > MAX_PRESET_DESC_CHARS:
        raise OpError(
            ErrorCode.INVALID,
            f"description must be at most {MAX_PRESET_DESC_CHARS} characters",
            field="description",
        )
    normalized = await normalize_members(members, project_id=project_id)
    custom = await _load_custom_presets()
    now = datetime.now(timezone.utc).isoformat()
    existing_idx = next((i for i, item in enumerate(custom) if item["name"].casefold() == checked_name.casefold()), None)
    preset_id = custom[existing_idx]["id"] if existing_idx is not None else f"preset-{uuid.uuid4().hex[:12]}"
    record = {
        "id": preset_id,
        "name": checked_name,
        "description": desc,
        "builtin": False,
        "updated_at": now,
        "members": [m.preset_dict() for m in normalized],
    }
    if existing_idx is not None:
        custom[existing_idx] = record
    else:
        if len(custom) >= MAX_CUSTOM_PRESETS:
            raise OpError(
                ErrorCode.INVALID,
                f"at most {MAX_CUSTOM_PRESETS} custom presets may be stored; delete an unused preset first",
            )
        custom.append(record)
    await _store_custom_presets(custom)
    return {"preset": _clone_preset(record), "presets": [_clone_preset(item) for item in BUILTIN_PRESETS] + custom}


async def delete_preset(preset_id: Any) -> dict[str, Any]:
    if not isinstance(preset_id, str) or not preset_id.strip():
        raise OpError(ErrorCode.INVALID, "preset id is required", field="id")
    target = preset_id.strip()
    if target in _BUILTIN_IDS:
        raise OpError(ErrorCode.FORBIDDEN, "built-in Quick Squad templates cannot be deleted", field="id")
    custom = await _load_custom_presets()
    remaining = [item for item in custom if item["id"] != target]
    if len(remaining) == len(custom):
        raise OpError(ErrorCode.NOT_FOUND, f"quick squad preset {target!r} not found")
    await _store_custom_presets(remaining)
    return {"deleted": target, "presets": [_clone_preset(item) for item in BUILTIN_PRESETS] + remaining}


async def launch_squad(
    *,
    project_id: Any,
    title: Any,
    goal: Any,
    members: Any,
    save_preset_name: Any = None,
    work_dir: Any = None,
    workspace_mode: Any = None,
    client_id: str | None = None,
    initiator: str = "operator",
    live_workers: Any = None,
) -> dict[str, Any]:
    if not isinstance(project_id, str) or not project_id.strip():
        raise OpError(ErrorCode.INVALID, "project_id is required", field="project_id")
    project_id = project_id.strip()
    project = await db_projects.get_project(project_id)
    if project is None:
        raise OpError(ErrorCode.NOT_FOUND, f"project {project_id!r} not found")

    if not isinstance(title, str) or not title.strip():
        raise OpError(ErrorCode.INVALID, "title is required", field="title")
    clean_title = " ".join(title.split())
    if len(clean_title) > MAX_TITLE_CHARS:
        raise OpError(ErrorCode.INVALID, f"title must be at most {MAX_TITLE_CHARS} characters", field="title")

    if not isinstance(goal, str) or not goal.strip():
        raise OpError(ErrorCode.INVALID, "goal is required", field="goal")
    clean_goal = goal.strip()
    if len(clean_goal) > MAX_GOAL_CHARS:
        raise OpError(ErrorCode.INVALID, f"goal must be at most {MAX_GOAL_CHARS} characters", field="goal")

    preset_name: str | None = None
    if save_preset_name is not None and str(save_preset_name).strip():
        preset_name = _validate_preset_name(save_preset_name)

    execution = ProjectExecution.from_row(project)
    normalized = await normalize_members(members, project_id=project_id, text_limit=execution.role_text_limit)
    requirement = compile_requirement(clean_title, clean_goal, normalized)
    compiled_roles = [member.task_role_dict() for member in normalized]

    task_data: dict[str, Any] = {
        "project_id": project_id,
        "title": clean_title,
        "requirement": requirement,
        "config": {
            "quick_squad": {
                "members": [member.launch_view() for member in normalized],
            }
        },
    }
    if isinstance(work_dir, str) and work_dir.strip():
        task_data["work_dir"] = work_dir.strip()
    if isinstance(workspace_mode, str) and workspace_mode.strip():
        task_data["workspace_mode"] = workspace_mode.strip()

    try:
        created = await projects.create_task_core(
            task_data,
            roles=compiled_roles,
            template_name="quick_squad",
            task_fields={
                "manager_id": "manager",
                "client_id": client_id,
                "initiator": initiator,
            },
        )
    except projects.RequestError as exc:
        code = {
            projects.HTTP_404: ErrorCode.NOT_FOUND,
            projects.HTTP_409: ErrorCode.CONFLICT,
        }.get(exc.status, ErrorCode.INVALID)
        raise OpError(code, str(exc)) from None

    lw = live_workers if live_workers is not None else projects.current_live_workers()
    effective_status = created["status"]
    if lw is not None:
        from . import live_workers as live_workers_mod
        if await live_workers_mod.default_coordinator_mode() == "employee":
            work_members = [m for m in normalized if m.kind is RoleKind.WORK]
            default_wt_mode = "worktree" if len(work_members) > 1 else "shared"
            worker_specs: list[dict[str, Any]] = []
            for member in normalized:
                is_rev = member.kind is RoleKind.REVIEW
                worker_specs.append({
                    "seat_key": member.role_key,
                    "role_kind": "review" if is_rev else "work",
                    "role_key": member.role_key,
                    "role_charter": f"Display name: {member.name}\n\n{member.instructions}",
                    "title": member.name,
                    "spec": f"Goal: {clean_goal}\n\nYour role ({member.name}):\n{member.instructions}",
                    "profile_id": member.profile_id,
                    "worktree_mode": "shared" if is_rev else default_wt_mode,
                    "work_dir": created["work_dir"],
                    "review_mode": "async" if is_rev else "async",
                })
            await lw.start_workers(
                task_id=created["task_id"],
                manager_id="manager",
                title=clean_title,
                project=project_id,
                work_dir=created["work_dir"],
                workers=worker_specs,
                review_enabled=any(m.kind is RoleKind.REVIEW for m in normalized),
            )
            effective_status = "executing"

    saved_preset: dict[str, Any] | None = None
    if preset_name is not None:
        saved = await save_preset(
            name=preset_name,
            members=[m.preset_dict() for m in normalized],
            description=clean_title,
            project_id=project_id,
        )
        saved_preset = saved["preset"]

    return {
        "task_id": created["task_id"],
        "status": effective_status,
        "created_at": created["created_at"],
        "project_id": created["project_id"],
        "title": clean_title,
        "members": [member.launch_view() for member in normalized],
        "saved_preset": saved_preset,
    }
