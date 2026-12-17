"""Read-only Digital Employee initial-state Prompt Assembly & ``SOUL.md`` synthesizer.

Composes a truthful, side-effect-free view of the exact startup prompt layers
and Turn-1 context assembled for a Digital Employee (the default unified
``manager`` or any scenario ``manager-<key>``), using the same builders and
layer ordering as live ``ManagerAgent`` launches and on-demand ``playbooks``
matching.

Zero model calls and zero hardcoded model/provider identifiers (RFC 0001).
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from ..db import (
    agent_setting_layers,
    digital_employee_autonomy as db_autonomy,
    managers as db_managers,
    profile_registry as db_profiles,
    projects as db_projects,
    role_configs as db_roles,
)
from . import (
    agent_settings,
    chat_settings,
    manager_installs,
    manager_persona_context,
    operator_profile,
    persona,
    playbooks,
    session_visibility,
    trust_graduation,
)
from .agent_settings import resolve as resolve_agent_settings
from .managers_api import DEFAULT_MANAGER_ID
from .profile_registry import AgentProfile, ResolvedAgentProfile
from .system_prompt import is_recommended
from .tiers import state_view
from .tiers.manager import (
    DEFAULT_SYSTEM_PROMPT,
    TOOLS_CONTRACT,
    ManagerDefinition,
    ManagerTools,
    TaskPolicy,
    TaskScope,
    client_scope_contract,
    default_definition,
    root_adjusted,
    scope_contract,
)
from .turn_context import TURN_CONTEXT_CONTRACT

logger = logging.getLogger(__name__)

VALID_AUDIENCES = frozenset({"operator", "group", "client"})


def _sha16(text: str) -> str:
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _definition_from_row(row: Mapping[str, Any] | None, *, builtin: bool) -> ManagerDefinition:
    if row is None:
        return default_definition()
    tools_raw = str(row.get("tools") or ("all" if builtin else "tasks"))
    scope_raw = str(row.get("task_scope") or ("all" if builtin else "own"))
    policy_raw = str(row.get("task_policy") or "free")
    try:
        tools = ManagerTools(tools_raw)
    except ValueError:
        tools = ManagerTools.ALL if builtin else ManagerTools.TASKS
    try:
        task_scope = TaskScope(scope_raw)
    except ValueError:
        task_scope = TaskScope.ALL if builtin else TaskScope.OWN
    try:
        task_policy = TaskPolicy(policy_raw)
    except ValueError:
        task_policy = TaskPolicy.FREE
    return ManagerDefinition(
        id=str(row.get("id") or DEFAULT_MANAGER_ID),
        name=str(row.get("name") or ("Manager" if builtin else row.get("id") or "")),
        description=str(row.get("description") or ""),
        system_prompt=row.get("system_prompt"),
        profile_id=row.get("profile_id"),
        tools=tools,
        task_scope=task_scope,
        task_policy=task_policy,
        enabled=bool(row.get("enabled", True)),
        builtin=builtin,
        revision=int(row.get("revision") or 0),
        idle_timeout_seconds=int(row.get("idle_timeout_seconds") or 0),
        scope_project_ids=tuple(str(pid) for pid in (row.get("scope_project_ids") or ())),
    )


async def _resolve_profile_summary(profile_override_id: str | None) -> dict[str, Any]:
    """Resolve effective AgentProfile + harness settings without loading credentials or launching runtimes."""
    warning = ""
    harness_text = ""
    custom_prompt = ""
    profile_id = profile_override_id or ""
    profile_name = ""
    runtime = ""
    model = ""
    system_prompt_mode = "append"
    try:
        raw_layers = await agent_setting_layers.list_layers(None)
        layers = agent_settings.index_layers(raw_layers, None)
        resolved = resolve_agent_settings("manager", layers, None)
        if profile_override_id:
            row = await db_profiles.get_profile(profile_override_id)
            if row is not None:
                profile = ResolvedAgentProfile.from_row(row) if "model_id" in row else AgentProfile.from_row(row)
                resolved = replace(resolved, profile=profile)
            else:
                warning = f"Configured Agent Profile '{profile_override_id}' was not found; falling back to Manager role profile."
        prof = resolved.profile
        profile_id = str(getattr(prof, "id", "") or getattr(prof, "profile_id", "") or profile_id)
        profile_name = str(getattr(prof, "name", "") or profile_id)
        rt_obj = getattr(prof, "runtime", None)
        if isinstance(rt_obj, str):
            runtime = rt_obj
        elif rt_obj is not None:
            runtime = str(
                getattr(rt_obj, "name", "")
                or getattr(rt_obj, "type", "")
                or getattr(rt_obj, "id", "")
                or ""
            )
        else:
            runtime = ""
        model = str(getattr(prof, "model", "") or getattr(prof, "model_id", "") or "")
        custom_prompt = str(getattr(prof, "custom_prompt", "") or "")
        harness_text = str(getattr(resolved.harness, "text", "") or "")
        try:
            mode_choice = agent_settings.system_prompt_mode_choice(resolved)
            system_prompt_mode = str(getattr(mode_choice, "value", mode_choice) or "append")
        except Exception:
            system_prompt_mode = str(getattr(resolved, "system_prompt_mode", "append") or "append")
    except Exception as exc:
        logger.debug("soul_assembly: unable to resolve full profile layer: %s", exc)
        warning = warning or "Runtime profile layer is using defaults (profile settings unavailable)."
    return {
        "profile_id": profile_id,
        "profile_name": profile_name,
        "runtime": runtime,
        "model": model,
        "system_prompt_mode": system_prompt_mode,
        "harness_text": harness_text,
        "custom_prompt": custom_prompt,
        "warning": warning,
    }


async def _safe_optional_contracts(builtin: bool) -> list[tuple[str, str]]:
    """Read optional platform contracts for the default Manager, matching ManagerAgent._composed_prompt."""
    if not builtin:
        return []
    extras: list[tuple[str, str]] = []
    try:
        from .ops.leads import LEADS_CONTRACT, leads_on

        if await leads_on():
            extras.append(("LEADS_CONTRACT", LEADS_CONTRACT))
    except Exception:
        pass
    try:
        from .ops.intents_recognize import CONTRACT as RECOGNIZE_CONTRACT, enabled as recognize_enabled

        if await recognize_enabled():
            extras.append(("INTENTS_RECOGNIZE_CONTRACT", RECOGNIZE_CONTRACT))
    except Exception:
        pass
    try:
        from .ops.manager_vault import VAULT_CONTRACT, manager_vault

        if await manager_vault() is not None:
            extras.append(("VAULT_CONTRACT", VAULT_CONTRACT))
    except Exception:
        pass
    try:
        if await state_view.enabled():
            extras.append(("STABLE_CONTEXT_CONTRACT", state_view.STABLE_CONTEXT_CONTRACT))
    except Exception:
        pass
    try:
        from .ops.delegate import DELEGATION_CONTRACT, has_enabled_domain_leaders

        if await has_enabled_domain_leaders():
            extras.append(("DELEGATION_CONTRACT", DELEGATION_CONTRACT))
    except Exception:
        pass
    try:
        if chat_settings.turn_context_enabled():
            extras.append(("TURN_CONTEXT_CONTRACT", TURN_CONTEXT_CONTRACT))
    except Exception:
        pass
    return extras


async def _safe_installs(manager_id: str) -> list[dict[str, Any]]:
    try:
        view = await manager_installs.list_installs(manager_id)
        return list(view.get("installs") or [])
    except Exception:
        return []


async def _safe_templates(manager_id: str) -> list[dict[str, Any]]:
    try:
        return await db_managers.list_templates(manager_id)
    except Exception:
        return []


async def _safe_projects() -> list[dict[str, Any]]:
    try:
        return await db_projects.list_projects()
    except Exception:
        return []


async def _safe_playbooks(manager_id: str) -> list[dict[str, Any]]:
    try:
        return await db_autonomy.list_playbooks(manager_id)
    except Exception:
        return []


async def _safe_watches(manager_id: str) -> list[dict[str, Any]]:
    try:
        return await db_autonomy.list_watches(manager_id)
    except Exception:
        return []


async def _safe_trust_policies(manager_id: str) -> list[dict[str, Any]]:
    try:
        return await db_autonomy.list_trust_policies(manager_id)
    except Exception:
        return []


async def _safe_operator_profile_text() -> str:
    """Read compiled operator profile text strictly read-only (never calls mark_main_holds)."""
    try:
        return (await operator_profile.resident_text()).strip()
    except Exception:
        return ""


def _layer(
    *,
    layer_id: str,
    order: int,
    envelope: str,
    title_zh: str,
    title_en: str,
    source: str,
    status: str,
    status_reason_zh: str,
    status_reason_en: str,
    edit_target: str,
    default_expanded: bool,
    content: str,
) -> dict[str, Any]:
    clean = content.strip()
    return {
        "layer_id": layer_id,
        "order": order,
        "envelope": envelope,
        "title_zh": title_zh,
        "title_en": title_en,
        "source": source,
        "status": status,
        "status_reason": status_reason_en,
        "status_reason_zh": status_reason_zh,
        "status_reason_en": status_reason_en,
        "chars": len(clean) if status == "active" else 0,
        "sha256": _sha16(clean) if clean else "",
        "edit_target": edit_target,
        "default_expanded": default_expanded,
        "content": clean,
    }


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    if not text:
        return '""'
    if any(ch in text for ch in (":", "#", "[", "]", "{", "}", ",", '"', "'")) or text[0] in ("-", "?", "!"):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


def _build_soul_markdown(
    *,
    employee: Mapping[str, Any],
    profile_info: Mapping[str, Any],
    audience: str,
    layers: Sequence[Mapping[str, Any]],
    playbook_index: Sequence[Mapping[str, Any]],
    matched_playbooks: Sequence[Mapping[str, Any]],
    sample_message: str,
) -> str:
    by_id = {layer["layer_id"]: layer for layer in layers}
    enabled_pb_count = sum(1 for pb in playbook_index if pb["enabled"])
    frontmatter = [
        "---",
        f"employee_id: {_yaml_scalar(employee['manager_id'])}",
        f"name: {_yaml_scalar(employee['name'])}",
        f"builtin: {_yaml_scalar(employee['builtin'])}",
        f"enabled: {_yaml_scalar(employee['enabled'])}",
        f"audience: {_yaml_scalar(audience)}",
        f"profile_id: {_yaml_scalar(profile_info.get('profile_id') or '')}",
        f"runtime: {_yaml_scalar(profile_info.get('runtime') or '')}",
        f"system_prompt_mode: {_yaml_scalar(profile_info.get('system_prompt_mode') or 'append')}",
        f"tools: {_yaml_scalar(employee['tools'])}",
        f"task_scope: {_yaml_scalar(employee['task_scope'])}",
        f"routing_mode: {_yaml_scalar(employee['routing_mode'])}",
        f"enabled_playbooks: {enabled_pb_count}",
        f"active_watches: {int(employee.get('active_watches', 0))}",
        "---",
    ]

    lines: list[str] = [
        *frontmatter,
        "",
        f"# SOUL.md — {employee['name']} (`{employee['manager_id']}`)",
        "",
        f"> Initial startup state assembled for audience `{audience}` (System Prompt -> Turn-1 Context -> Autonomy).",
        "",
        "## 1. Runtime & Model Harness (System Prompt L0–L1)",
        "",
        f"- **Profile**: `{profile_info.get('profile_name') or profile_info.get('profile_id') or 'Manager default'}`",
        f"- **Runtime**: `{profile_info.get('runtime') or 'default'}` · **Prompt Mode**: `{profile_info.get('system_prompt_mode') or 'append'}`",
    ]
    if profile_info.get("model"):
        lines.append(f"- **Model**: `{profile_info['model']}`")
    runtime_layer = by_id["runtime_profile"]
    if runtime_layer["status"] == "active" and runtime_layer["content"]:
        lines.extend(["", "```text", runtime_layer["content"], "```"])
    else:
        lines.extend(["", f"_Runtime layer ({runtime_layer['status']}): {runtime_layer['status_reason_en']}_"])

    soul_layer = by_id["core_soul"]
    lines.extend([
        "",
        "## 2. Core Responsibility Prompt / SOUL (System Prompt L2)",
        "",
        f"_Source: `{soul_layer['source']}` · status=`{soul_layer['status']}` · {soul_layer['chars']} chars_",
        "",
    ])
    if soul_layer["status"] == "active" and soul_layer["content"]:
        lines.append(soul_layer["content"])
    else:
        lines.append(f"_{soul_layer['status_reason_en']}_")

    contracts_layer = by_id["contracts_scope"]
    lines.extend([
        "",
        "## 3. Capability Contracts & Scope Boundary (System Prompt L3)",
        "",
        f"- **Tools**: `{employee['tools']}` · **Task Scope**: `{employee['task_scope']}` · **Task Policy**: `{employee['task_policy']}`",
        f"- **Access Scope**: `{employee['access_scope']}`"
        + (f" · **Default Capability Set**: `{employee['default_scope_id']}`" if employee.get("default_scope_id") else ""),
        f"- **Contracts**: `{contracts_layer['source']}` ({contracts_layer['chars']} chars)",
    ])

    skills_layer = by_id["skills_mcp"]
    lines.extend([
        "",
        "## 4. Mounted Skills, Plugins & MCP (Process Mount)",
        "",
        skills_layer["content"] or "_No explicit skills, plugins, or MCP servers mounted._",
    ])

    persona_layer = by_id["persona_profile"]
    lines.extend([
        "",
        "## 5. Identity, Routing & Persona (Turn-1 Context)",
        "",
        f"- **Employee ID**: `{employee['manager_id']}` ({'Digital Employee' if employee['builtin'] else 'Domain Digital Employee'})",
        f"- **Status**: {'Enabled' if employee['enabled'] else 'Disabled'}",
        f"- **Routing**: mode=`{employee['routing_mode']}`, priority=`{employee['routing_priority']}`"
        + (f", aliases=`{', '.join('#' + a for a in employee['routing_aliases'])}`" if employee["routing_aliases"] else ""),
    ])
    if employee.get("description"):
        lines.append(f"- **Description**: {employee['description']}")
    if employee.get("routing_hint"):
        lines.append(f"- **Routing Hint**: {employee['routing_hint']}")
    lines.append("")
    if persona_layer["status"] == "active" and persona_layer["content"]:
        lines.append(persona_layer["content"])
    else:
        lines.append(f"_Persona / operator profile ({persona_layer['status']}): {persona_layer['status_reason_en']}_")

    workspace_layer = by_id["initial_workspace_state"]
    lines.extend([
        "",
        "## 6. Initial Workspace Snapshot (Turn-1 Context)",
        "",
        workspace_layer["content"] if workspace_layer["status"] == "active" and workspace_layer["content"]
        else f"_{workspace_layer['status_reason_en']}_",
    ])

    lines.extend(["", "## 7. On-Demand Playbooks (Turn-1 Injection)", ""])
    if not playbook_index:
        lines.append("_No Playbooks configured yet._")
    else:
        lines.append("Playbooks stay out of the idle startup prompt (0 chars) and inject on demand when keywords match:")
        lines.append("")
        for pb in playbook_index:
            kw = ", ".join(pb["trigger_keywords"]) if pb["trigger_keywords"] else "—"
            state_tag = "enabled" if pb["enabled"] else "disabled"
            lines.append(
                f"- `{pb['slug']}` — **{pb['title']}** ({state_tag}, stakes=`{pb['stakes_level']}`, "
                f"{pb['sop_chars']} chars) · triggers: `{kw}`"
            )
    if sample_message.strip():
        lines.extend(["", f"### Simulation Result for Sample Message: `{sample_message.strip()}`", ""])
        if matched_playbooks:
            for item in matched_playbooks:
                pb = item["playbook"]
                lines.append(
                    f"- Matched **`{pb['slug']}`** (score={item['score']}, keywords={', '.join(item['matched_keywords']) or 'token'})"
                )
        else:
            lines.append("_No Playbooks matched this sample message._")

    autonomy_layer = by_id["autonomy_posture"]
    lines.extend([
        "",
        "## 8. Autonomy Posture (EntityWatches & Trust Boundaries)",
        "",
        autonomy_layer["content"] or "_No active EntityWatches or Trust Policies._",
        "",
    ])
    return "\n".join(lines).strip() + "\n"


async def assemble_employee_soul(
    manager_id: str = DEFAULT_MANAGER_ID,
    *,
    audience: str = "operator",
    sample_message: str = "",
    max_playbooks: int = playbooks.DEFAULT_MAX_PLAYBOOKS,
    max_playbook_chars: int = playbooks.DEFAULT_MAX_PLAYBOOK_CHARS,
) -> dict[str, Any]:
    """Assemble the complete initial-state prompt pipeline and synthesized ``SOUL.md`` for a Digital Employee."""
    emp_id = (manager_id or DEFAULT_MANAGER_ID).strip() or DEFAULT_MANAGER_ID
    aud = (audience or "operator").strip().lower()
    if aud not in VALID_AUDIENCES:
        raise ValueError(f"audience must be one of {sorted(VALID_AUDIENCES)}, got {audience!r}")

    builtin = emp_id == DEFAULT_MANAGER_ID
    row = await db_managers.get_manager(emp_id)
    if not builtin and row is None:
        raise LookupError(f"Digital employee '{emp_id}' not found")

    definition = _definition_from_row(row, builtin=builtin)
    routing_aliases = list((row or {}).get("routing_aliases") or ())
    routing_hint = str((row or {}).get("routing_hint") or "")
    routing_mode = str((row or {}).get("routing_mode") or ("global" if builtin else "explicit_only"))
    access_scope = str((row or {}).get("access_scope") or "operator_only")
    default_scope_id = (row or {}).get("default_scope_id")
    routing_priority = int((row or {}).get("routing_priority") if (row or {}).get("routing_priority") is not None else 100)

    # Core role prompt / SOUL
    role_prompt_recommended = False
    if builtin:
        role_cfg = await db_roles.get_config("manager") or {}
        raw_prompt = role_cfg.get("system_prompt") or DEFAULT_SYSTEM_PROMPT
        default_prompt = role_cfg.get("default_prompt") or DEFAULT_SYSTEM_PROMPT
        role_prompt_recommended = is_recommended(raw_prompt, default_prompt)
        core_soul_text = root_adjusted(raw_prompt) if role_prompt_recommended else raw_prompt
        core_soul_source = "role_configs[manager] (default)" if role_prompt_recommended else "role_configs[manager] (custom)"
    else:
        core_soul_text = str(definition.system_prompt or "")
        core_soul_source = "managers.system_prompt"

    # Read-only metadata lookups
    profile_info = await _resolve_profile_summary(definition.profile_id)
    optional_contracts = await _safe_optional_contracts(builtin)
    installs = await _safe_installs(emp_id)
    templates = await _safe_templates(emp_id)
    projects = await _safe_projects()
    playbook_rows = await _safe_playbooks(emp_id)
    watch_rows = await _safe_watches(emp_id)
    trust_rows = await _safe_trust_policies(emp_id)

    # =========================================================================
    # System Prompt Envelope (Contiguous Layers 1..4)
    # =========================================================================

    # Layer 1: Runtime & Agent Profile (L0 custom_prompt -> L1 harness, matching system_prompt.py)
    runtime_blocks: list[str] = []
    if profile_info["custom_prompt"]:
        runtime_blocks.append(f"### Agent Profile Custom Prompt (L0)\n{profile_info['custom_prompt']}")
    if profile_info["harness_text"]:
        runtime_blocks.append(f"### Runtime Harness (L1)\n{profile_info['harness_text']}")
    runtime_content = "\n\n".join(runtime_blocks)
    if aud == "group":
        l1_status = "omitted"
        l1_reason_en = "Shared group session uses CHAT_SESSION_ALLOWLIST (harness and profile custom prompt omitted)."
        l1_reason_zh = "共享群聊走 CHAT_SESSION_ALLOWLIST，自动剥离 Harness 与 Profile 自定义提示词。"
    elif aud == "client":
        l1_status = "omitted"
        l1_reason_en = "API client session uses CLIENT_ALLOWLIST (harness and profile custom prompt omitted)."
        l1_reason_zh = "API 客户端会话走 CLIENT_ALLOWLIST，自动剥离 Harness 与 Profile 自定义提示词。"
    elif runtime_content:
        l1_status = "active"
        prof_label = profile_info["profile_name"] or profile_info["profile_id"] or "default"
        l1_reason_en = f"Profile '{prof_label}' active ({profile_info['system_prompt_mode']} mode)."
        l1_reason_zh = f"已挂载配置方案「{prof_label}」（{profile_info['system_prompt_mode']} 模式）。"
    else:
        l1_status = "standby"
        l1_reason_en = profile_info["warning"] or "Using runtime built-in harness with no extra profile custom prompt."
        l1_reason_zh = "使用运行时默认 Harness，未额外叠加 Profile 自定义提示词。"

    layer_runtime = _layer(
        layer_id="runtime_profile",
        order=1,
        envelope="system_prompt",
        title_zh="运行时与模型基座 (Agent Profile)",
        title_en="Runtime & Agent Profile",
        source=f"agent_settings + profile_registry ({profile_info['profile_id'] or 'manager-default'})",
        status=l1_status,
        status_reason_zh=l1_reason_zh,
        status_reason_en=l1_reason_en,
        edit_target="config:profile",
        default_expanded=False,
        content=runtime_content if l1_status == "active" else "",
    )

    # Layer 2: Core Role Prompt / SOUL (mirrors ManagerAgent._composed_prompt)
    if aud == "group":
        l2_status = "omitted"
        l2_reason_en = "Shared group session omits private operator role prompt; PUBLIC_PROMPT is applied in Layer 3."
        l2_reason_zh = "共享群聊默认隔离操作者角色提示词，改由第 3 层 PUBLIC_PROMPT 约束边界。"
        l2_content = ""
    elif aud == "client" and builtin:
        l2_status = "omitted"
        l2_reason_en = "Default Manager API client sessions omit operator role_configs[manager]; CLIENT_CONTRACT replaces it in Layer 3."
        l2_reason_zh = "默认主员工的 API 客户端会话会隔离操作者角色提示词，改由第 3 层 CLIENT_CONTRACT 接管。"
        l2_content = ""
    elif core_soul_text.strip():
        l2_status = "active"
        if builtin and role_prompt_recommended:
            l2_reason_en = "Built-in recommended Manager role prompt injected into system prompt."
            l2_reason_zh = "使用系统推荐的默认主员工核心角色提示词。"
        else:
            l2_reason_en = "Injected into every session's system prompt."
            l2_reason_zh = "已注入该数字员工的核心职责提示词（SOUL）。"
        l2_content = core_soul_text
    else:
        l2_status = "standby"
        l2_reason_en = "No custom system prompt configured."
        l2_reason_zh = "尚未填写核心系统提示词。"
        l2_content = ""

    layer_soul = _layer(
        layer_id="core_soul",
        order=2,
        envelope="system_prompt",
        title_zh="核心职责提示词 (SOUL)",
        title_en="Core Responsibility Prompt (SOUL)",
        source=core_soul_source,
        status=l2_status,
        status_reason_zh=l2_reason_zh,
        status_reason_en=l2_reason_en,
        edit_target="config:prompt",
        default_expanded=l2_status == "active",
        content=l2_content,
    )

    # Layer 3: Platform Contracts & Scope Boundary (mirrors ManagerAgent._composed_prompt)
    contract_names: list[str] = []
    contract_parts: list[str] = []
    if aud == "group":
        contract_names.extend(["CHAT_SESSION_ALLOWLIST", "PUBLIC_PROMPT", "SHARED_SPEAKERS"])
        contract_parts.append(session_visibility.PUBLIC_PROMPT)
        contract_parts.append(session_visibility.SHARED_SPEAKERS_NOTE)
        l3_reason_en = "Shared group fail-closed boundary: PUBLIC_PROMPT + shared-speakers note (no operator tools)."
        l3_reason_zh = "共享群聊安全收口：注入 PUBLIC_PROMPT 与多人发言标注，屏蔽操作者私密工具。"
    elif aud == "client":
        contract_names.append("CLIENT_CONTRACT")
        contract_parts.append(session_visibility.CLIENT_CONTRACT)
        if not builtin:
            contract_names.append("CLIENT_SCOPE_CONTRACT")
            contract_parts.append(client_scope_contract(definition, has_templates=bool(templates)))
            l3_reason_en = f"API client allowlist + scenario task scope ({definition.task_scope.value}, policy={definition.task_policy.value})."
            l3_reason_zh = f"API 客户端白名单契约 + 场景任务范围（scope={definition.task_scope.value}，策略={definition.task_policy.value}）。"
        else:
            l3_reason_en = "API client fail-closed contract: task tools only (settings, vault, leads, and operator chats isolated)."
            l3_reason_zh = "API 客户端安全白名单：仅开放任务工具，隔离设置、知识库、线索与操作者会话。"
    else:  # operator
        contract_names.append("TOOLS_CONTRACT")
        contract_parts.append(root_adjusted(TOOLS_CONTRACT))
        if not builtin:
            contract_names.append("SCOPE_CONTRACT")
            contract_parts.append(scope_contract(definition, has_templates=bool(templates)))
        else:
            for cname, cbody in optional_contracts:
                contract_names.append(cname)
                contract_parts.append(cbody)
        l3_reason_en = f"Operator full boundary: tools={definition.tools.value}, task_scope={definition.task_scope.value}, policy={definition.task_policy.value}."
        l3_reason_zh = f"操作者权限边界：工具={definition.tools.value}，任务范围={definition.task_scope.value}，创建策略={definition.task_policy.value}。"

    layer_contracts = _layer(
        layer_id="contracts_scope",
        order=3,
        envelope="system_prompt",
        title_zh="平台能力契约与权限边界",
        title_en="Capability Contracts & Scope Boundary",
        source="+".join(contract_names),
        status="active" if contract_parts else "standby",
        status_reason_zh=l3_reason_zh,
        status_reason_en=l3_reason_en,
        edit_target="config:scope",
        default_expanded=False,
        content="\n\n".join(part.strip() for part in contract_parts if part.strip()),
    )

    # Layer 4: Mounted Skills, Plugins & MCP (process launch workspace mount)
    enabled_installs = [item for item in installs if item.get("enabled", True)]
    disabled_installs = [item for item in installs if not item.get("enabled", True)]
    install_lines = [
        f"- [{item.get('kind', 'skill')}] {item.get('name') or item.get('item_id')} "
        f"(`{item.get('item_id')}`, {'inherited' if item.get('inherited') else 'explicit'})"
        for item in enabled_installs
    ]
    if disabled_installs:
        install_lines.append(f"- ({len(disabled_installs)} disabled install(s) not mounted)")
    layer_skills = _layer(
        layer_id="skills_mcp",
        order=4,
        envelope="system_prompt",
        title_zh="已挂载 Skills、插件与 MCP",
        title_en="Mounted Skills, Plugins & MCP",
        source="manager_installs",
        status="active" if enabled_installs else "standby",
        status_reason_zh=(
            f"启动时已向独立工作区挂载 {len(enabled_installs)} 项启用的技能/插件/MCP。"
            if enabled_installs
            else "未挂载额外的 Skills、插件或 MCP 服务。"
        ),
        status_reason_en=(
            f"{len(enabled_installs)} enabled item(s) mounted into isolated employee workspace at launch."
            if enabled_installs
            else "No extra Skills, Plugins, or MCP servers mounted."
        ),
        edit_target="bindings:installs",
        default_expanded=False,
        content="\n".join(install_lines),
    )

    # =========================================================================
    # Turn-1 Context Envelope (Contiguous Layers 5..7)
    # =========================================================================

    # Layer 5: Persona & Operator Profile (audience-aware)
    persona_blocks: list[str] = []
    if builtin:
        live_persona = persona.current()
        has_persona = bool(live_persona.name or live_persona.address or live_persona.tone or live_persona.notes)
        if aud == "operator":
            p_lines = manager_persona_context.section(emp_id, manager_persona_context.Scope.FULL)
            if p_lines:
                persona_blocks.append("\n".join(p_lines).strip())
            op_text = await _safe_operator_profile_text()
            if op_text:
                persona_blocks.append(f"{operator_profile.HEADING}\n{op_text}")
            if persona_blocks:
                p_status = "active"
                p_reason_en = "Full persona and resident operator profile are injected in operator DM/console turns."
                p_reason_zh = "操作者私聊/控制台首轮注入完整人设（称呼/语气/备注）与常驻用户画像。"
            else:
                p_status = "standby"
                p_reason_en = "No custom Persona (name/address/tone/notes) or resident operator profile set yet."
                p_reason_zh = "尚未配置人设（称呼/语气/补充说明）或常驻用户画像。"
        elif aud == "group":
            p_lines = manager_persona_context.section(emp_id, manager_persona_context.Scope.NAME)
            if p_lines:
                persona_blocks.append("\n".join(p_lines).strip())
                p_status = "active"
                p_reason_en = "Shared group scope: only display name is included; private address/tone/notes and operator profile are omitted."
                p_reason_zh = "共享群聊仅保留名称，私密称呼/语气/备注与用户画像均自动隔离。"
            else:
                p_status = "omitted"
                p_reason_en = (
                    "Private persona fields (address/tone/notes) and operator profile are omitted in shared group turns."
                    if has_persona
                    else "No persona name configured; private operator profile is omitted in shared group turns."
                )
                p_reason_zh = "共享群聊自动隔离私密人设字段与用户画像。"
        else:  # client
            p_lines = manager_persona_context.section(emp_id, manager_persona_context.Scope.NAME)
            if p_lines:
                persona_blocks.append("\n".join(p_lines).strip())
                p_status = "active"
                p_reason_en = "API client scope (CLIENT_ALLOWLIST): only display name is included; private persona notes and operator profile are omitted."
                p_reason_zh = "API 客户端仅保留名称，私密人设备注与操作者画像全部隔离。"
            else:
                p_status = "omitted"
                p_reason_en = "Private persona fields and operator profile are isolated and omitted in API client sessions."
                p_reason_zh = "API 客户端会话自动隔离私密人设与操作者画像。"
    else:
        p_status = "omitted"
        p_reason_en = "This digital employee defines identity directly in its Responsibility Prompt (SOUL); shared manager.persona does not apply."
        p_reason_zh = "该数字员工的身份直接定义在其核心职责提示词中，不继承 manager.persona。"

    layer_persona = _layer(
        layer_id="persona_profile",
        order=5,
        envelope="turn_context",
        title_zh="人设与操作者画像 (Persona)",
        title_en="Persona & Operator Profile",
        source="manager.persona + operator_profile" if builtin else "not_applicable (scenario employee)",
        status=p_status,
        status_reason_zh=p_reason_zh,
        status_reason_en=p_reason_en,
        edit_target="config:persona" if builtin else "config:prompt",
        default_expanded=p_status == "active",
        content="\n\n".join(persona_blocks),
    )

    # Layer 6: Initial Turn Workspace State Snapshot
    visible_projects = projects
    if definition.task_scope is TaskScope.PROJECTS:
        scoped_set = set(definition.scope_project_ids)
        visible_projects = [p for p in projects if str(p.get("id") or p.get("project_id") or "") in scoped_set]
    ws_lines: list[str] = []
    if visible_projects:
        ws_lines.append(f"Visible projects ({len(visible_projects)}):")
        for p in visible_projects[:12]:
            pid = p.get("id") or p.get("project_id") or ""
            ws_lines.append(f"  - {p.get('name') or pid} (`{pid}`)")
        if len(visible_projects) > 12:
            ws_lines.append(f"  - … and {len(visible_projects) - 12} more")
    else:
        ws_lines.append("Visible projects: none")
    if templates:
        ws_lines.append(f"\nTask templates ({len(templates)}):")
        for tpl in templates[:12]:
            ws_lines.append(f"  - {tpl.get('name') or tpl.get('key')} (`{tpl.get('key')}`)")
    if builtin:
        try:
            from .ops import delegate as ops_delegate

            peer_leaders = await ops_delegate.list_enabled_domain_leaders()
            if peer_leaders:
                ws_lines.append(f"\nPeer Digital Employees available for delegation ({len(peer_leaders)}):")
                for leader in peer_leaders[:12]:
                    lid = leader.get("id") or ""
                    lname = leader.get("name") or lid
                    lhint = str(leader.get("routing_hint") or leader.get("description") or "").strip()
                    ws_lines.append(f"  - {lname} (`{lid}`)" + (f" — {lhint[:120]}" if lhint else ""))
        except Exception:
            pass
    if routing_aliases or routing_hint:
        ws_lines.append(
            f"\nRouting: mode={routing_mode}, priority={routing_priority}, "
            f"aliases={', '.join('#' + a for a in routing_aliases) or 'none'}"
        )
        if routing_hint:
            ws_lines.append(f"Routing hint: {routing_hint}")
    ws_status = "active" if (aud != "group" and (visible_projects or templates or routing_aliases)) else (
        "omitted" if aud == "group" else "standby"
    )
    if aud == "group":
        ws_reason_en = "Shared group turns omit global projects, ready tasks, open gates, and goals."
        ws_reason_zh = "共享群聊隔离全局项目、待办任务、确认门禁与目标快照。"
    else:
        ws_reason_en = f"{len(visible_projects)} visible project(s), {len(templates)} task template(s) loaded into Turn-1 state_view."
        ws_reason_zh = f"首轮 state_view 注入 {len(visible_projects)} 个可见项目与 {len(templates)} 个任务模板。"

    layer_workspace = _layer(
        layer_id="initial_workspace_state",
        order=6,
        envelope="turn_context",
        title_zh="首轮工作区环境快照 (state_view)",
        title_en="Initial Workspace Snapshot (state_view)",
        source="state_view (projects + templates + routing)",
        status=ws_status,
        status_reason_zh=ws_reason_zh,
        status_reason_en=ws_reason_en,
        edit_target="config:identity" if builtin else "config:templates",
        default_expanded=False,
        content="\n".join(ws_lines) if ws_status == "active" else "",
    )

    # Layer 7: On-Demand Playbooks (+ live sample_message simulation)
    parsed_playbooks = [playbooks.Playbook.from_mapping(pb) for pb in playbook_rows]
    enabled_playbooks = [pb for pb in parsed_playbooks if pb.enabled]
    playbook_index = [
        {
            "playbook_id": pb.playbook_id,
            "slug": pb.slug,
            "title": pb.title,
            "trigger_keywords": list(pb.trigger_keywords),
            "stakes_level": pb.stakes_level,
            "enabled": pb.enabled,
            "sop_chars": len(pb.sop_markdown.strip()),
        }
        for pb in parsed_playbooks
    ]
    sample_clean = (sample_message or "").strip()
    matched_objs: list[playbooks.MatchedPlaybook] = []
    injected_playbook_md = ""
    if sample_clean and enabled_playbooks:
        matched_objs = playbooks.select_relevant_playbooks(
            enabled_playbooks,
            sample_clean,
            max_playbooks=max_playbooks,
            max_chars=max_playbook_chars,
        )
        injected_playbook_md = playbooks.render_playbook_injection(matched_objs, max_chars=max_playbook_chars)
    matched_dicts = [m.to_dict() for m in matched_objs]
    if matched_objs:
        pb_status = "active"
        pb_reason_en = f"Matched {len(matched_objs)} of {len(enabled_playbooks)} enabled Playbook(s) for sample message."
        pb_reason_zh = f"测试消息命中 {len(matched_objs)}/{len(enabled_playbooks)} 份已启用职责手册并按需注入。"
        pb_content = injected_playbook_md
    else:
        pb_status = "standby"
        if sample_clean:
            pb_reason_en = f"0 of {len(enabled_playbooks)} enabled Playbook(s) matched the sample message (0 chars injected)."
            pb_reason_zh = f"测试消息未命中 {len(enabled_playbooks)} 份已启用手册中的任何一份（0 字符注入）。"
        elif enabled_playbooks:
            pb_reason_en = f"{len(enabled_playbooks)} enabled Playbook(s) on standby (0 chars at idle startup; injected on demand when triggered)."
            pb_reason_zh = f"{len(enabled_playbooks)} 份已启用职责手册处于待命态（启始 0 字符冗余，命中关键词时按需注入）。"
        else:
            pb_reason_en = "No enabled Playbooks configured."
            pb_reason_zh = "尚未配置已启用的职责手册。"
        pb_content = "\n".join(
            f"- `{pb.slug}` ({pb.title}) · triggers: {', '.join(pb.trigger_keywords) or '—'} · {len(pb.sop_markdown.strip())} chars"
            for pb in enabled_playbooks
        )

    layer_playbooks = _layer(
        layer_id="on_demand_playbooks",
        order=7,
        envelope="turn_context",
        title_zh="按需职责手册 (On-Demand Playbooks)",
        title_en="On-Demand Playbooks",
        source=f"playbooks ({len(enabled_playbooks)} enabled)",
        status=pb_status,
        status_reason_zh=pb_reason_zh,
        status_reason_en=pb_reason_en,
        edit_target="studio:playbooks",
        default_expanded=bool(matched_objs),
        content=pb_content,
    )

    # =========================================================================
    # Autonomy Posture Envelope (Layer 8)
    # =========================================================================

    active_watches = [w for w in watch_rows if w.get("state") not in {"resolved", "closed"}]
    autonomy_lines: list[str] = []
    if active_watches:
        autonomy_lines.append(f"Active EntityWatches ({len(active_watches)}):")
        for w in active_watches[:10]:
            takeover = " [human_takeover]" if w.get("human_takeover") else ""
            autonomy_lines.append(
                f"  - [{w.get('state')}] {w.get('entity_kind')}:{w.get('entity_ref')}{takeover}"
            )
    if trust_rows:
        autonomy_lines.append(f"\nTrust Matrix Policies ({len(trust_rows)}):")
        for pol in trust_rows[:12]:
            decision = trust_graduation.evaluate_autonomy(pol)
            gate_str = "gate required" if decision.requires_gate else "auto-allowed"
            autonomy_lines.append(
                f"  - {pol.get('action_class')}: stakes={pol.get('stakes_level')} -> "
                f"effective={decision.effective_autonomy.value} ({gate_str})"
            )
    layer_autonomy = _layer(
        layer_id="autonomy_posture",
        order=8,
        envelope="autonomy",
        title_zh="实体盯防与信任边界 (Watches & Trust)",
        title_en="EntityWatches & Trust Boundaries",
        source=f"entity_watches ({len(active_watches)} active) + trust_policies ({len(trust_rows)})",
        status="active" if autonomy_lines else "standby",
        status_reason_zh=(
            f"{len(active_watches)} 项活跃盯防与 {len(trust_rows)} 条信任分级规则共同约束自主动作边界。"
            if autonomy_lines
            else "暂未配置活跃实体盯防或自定义信任矩阵规则。"
        ),
        status_reason_en=(
            f"{len(active_watches)} active watch(es) and {len(trust_rows)} trust policy rule(s) govern autonomous actions."
            if autonomy_lines
            else "No active EntityWatches or custom Trust Policies configured."
        ),
        edit_target="studio:watches",
        default_expanded=False,
        content="\n".join(autonomy_lines),
    )

    layers = [
        layer_runtime,
        layer_soul,
        layer_contracts,
        layer_skills,
        layer_persona,
        layer_workspace,
        layer_playbooks,
        layer_autonomy,
    ]

    system_prompt_chars = sum(l["chars"] for l in layers if l["envelope"] == "system_prompt")
    triggered_playbooks_chars = layer_playbooks["chars"]
    initial_turn_context_chars = sum(
        l["chars"] for l in layers if l["envelope"] == "turn_context" and l["layer_id"] != "on_demand_playbooks"
    )
    total_initial_chars = system_prompt_chars + initial_turn_context_chars + triggered_playbooks_chars
    estimated_tokens = max(1, round(total_initial_chars / 3.5)) if total_initial_chars > 0 else 0
    core_soul_chars = len(core_soul_text.strip())

    employee_meta = {
        "manager_id": emp_id,
        "name": definition.name,
        "description": definition.description,
        "builtin": builtin,
        "enabled": definition.enabled,
        "tools": definition.tools.value,
        "task_scope": definition.task_scope.value,
        "task_policy": definition.task_policy.value,
        "routing_mode": routing_mode,
        "routing_aliases": routing_aliases,
        "routing_hint": routing_hint,
        "routing_priority": routing_priority,
        "access_scope": access_scope,
        "default_scope_id": default_scope_id,
        "profile_id": profile_info["profile_id"] or None,
        "profile_name": profile_info["profile_name"],
        "runtime": profile_info["runtime"],
        "model": profile_info["model"],
        "system_prompt_mode": profile_info["system_prompt_mode"],
        "profile_warning": profile_info["warning"],
        "active_watches": len(active_watches),
        "enabled_playbooks": len(enabled_playbooks),
        "mounted_installs": len(enabled_installs),
    }

    soul_markdown = _build_soul_markdown(
        employee=employee_meta,
        profile_info=profile_info,
        audience=aud,
        layers=layers,
        playbook_index=playbook_index,
        matched_playbooks=matched_dicts,
        sample_message=sample_clean,
    )

    return {
        "employee": employee_meta,
        "audience": aud,
        "sample_message": sample_clean,
        "budget": {
            "system_prompt_chars": system_prompt_chars,
            "initial_turn_context_chars": initial_turn_context_chars,
            "triggered_playbooks_chars": triggered_playbooks_chars,
            "total_initial_chars": total_initial_chars,
            "estimated_tokens": estimated_tokens,
            "core_soul_chars": core_soul_chars,
            "recommended_soul_max_chars": playbooks.DEFAULT_MAX_SOUL_CHARS,
            # PromptDietWizard operates on scenario employees' managers.system_prompt (not built-in role_configs).
            "needs_prompt_diet": (not builtin) and (core_soul_chars > playbooks.DEFAULT_MAX_SOUL_CHARS),
        },
        "layers": layers,
        "playbook_index": playbook_index,
        "matched_playbooks": matched_dicts,
        "soul_markdown": soul_markdown,
    }
