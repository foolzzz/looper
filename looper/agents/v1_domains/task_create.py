"""Full dashboard task creation through the shared task core; no Manager Tool changes."""

import logging

from ...db import agent_setting_layers, managers as db_managers, projects as db_projects, tasks, workflows as db_workflows
from .. import projects, workflows, task_conversations_settings, task_manager_settings
from .task_direct import PROFILE_VIEW
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _STR, _NULL_STR, _INT, _BOOL
from ..ops import ErrorCode, OpError
from ..ops.config import answered
from ..profile_registry import selection_lock
from ..project_execution import (ADVISOR_BUDGETS, ADVISOR_COUNTS, FIELDS, ROOM_LIMITS, SUBAGENT_FIELDS,
                                 SUBAGENT_BUDGETS, SUBAGENT_COUNTS, ProjectExecution, format_usd)

logger = logging.getLogger(__name__)

WORKSPACE_MODE = {"type": "string", "enum": ["in_place", "worktree"]}
WORKSPACE_WARNING = _object({
    "kind": {"type": "string", "enum": ["not_git", "uncommitted", "shared", "large_checkout"]},
    "text": _STR, "bytes": _INT, "files": _array(_STR),
    "tasks": _array(_object({"task_id": _STR, "name": _STR, "status": _STR, "mode": WORKSPACE_MODE}))},
    ["kind", "text"])
WORKSPACE_CHECK = _object({
    "workspace": _STR, "mode": WORKSPACE_MODE, "requested_mode": WORKSPACE_MODE,
    "default_mode": WORKSPACE_MODE,
    "git": {**_object({"repository": _STR, "branch": _NULL_STR, "head": _STR, "base_commit": _STR},
                       ["repository", "branch", "head"]), "type": ["object", "null"]},
    "warnings": _array(WORKSPACE_WARNING),
    "notes": _object({"found": _BOOL, "files": _array(_STR), "omitted": _array(_STR), "error": _STR},
                     ["found", "files", "omitted"]), "notes_on": _BOOL},
    ["workspace", "mode", "requested_mode", "git", "warnings", "notes"])


def _choice(*values):
    return {"type": ["string", "null"], "enum": [*values, "", None]}


def _inherit(kind, **fields):
    return {"anyOf": [{"type": [kind, "null"], **fields}, {"const": ""}]}


# The shared core accepts the project's execution fields as well as its descriptive fields.
NEW_PROJECT_FIELDS = _object({
    "name": {"type": "string", "minLength": 1, "pattern": r"\S"},
    "description": _STR, "work_dir": _STR,
    "background": _STR,
    "default_manager_id": _NULL_STR,
    "task_budget_usd": _inherit("number"),
    "task_budget_action": _choice("fail", "wrap_up"), "review_policy": _choice("planner", "all"),
    "distill_lessons": {"type": ["string", "boolean", "null"],
                        "enum": ["off", "draft", "write", "", True, False, None],
                        "description": "Lessons mode; true maps to write, false, null and empty string map to off."},
    "memory_lessons": {"type": ["string", "null"], "enum": ["off", "on", None]},
    "step_workspaces": _choice("shared", "worktree"), "task_workspaces": _choice("in_place", "worktree"),
    **dict.fromkeys(("workspace_links", "verification_paths", "advisor_internal_domains"),
                    _inherit("array", items=_STR)),
    "advisor_fallback_profile": _inherit("string"),
    **{field: _choice("on", "off") for field in (
        "operator_notes", "vault", "planner_roles", "dependency_conditions", "wait_commands", "user_gates", "agent_room",
        "advisor", "subagents")},
    **{field: _inherit("integer") for field in (
        "supervise_interval_seconds", "max_step_retries", "role_text_max_chars", "gate_reminder_hours", *ROOM_LIMITS,
        *ADVISOR_COUNTS, *SUBAGENT_COUNTS)},
    **{field: _inherit("number") for field in ("room_consult_budget_usd", *ADVISOR_BUDGETS, *SUBAGENT_BUDGETS)}}, ["name"], closed=True)
REQUEST = {**_object({
    "requirement": {"type": "string", "minLength": 1, "maxLength": 32_000, "pattern": r"\S"},
    "project_id": {"type": "string", "minLength": 1}, "project": NEW_PROJECT_FIELDS,
    "work_dir": _STR, "config": {"type": "object"}, "goal_id": _STR, "workflow": _STR,
    "manager_id": {"type": "string", "minLength": 1},
    "profile_overrides": _object({role: _STR
                                  for role in projects.TASK_PROFILE_ROLES}, [], closed=True),
    "advisor_profile_id": {"type": ["string", "null"], "minLength": 1},
    "workspace_mode": WORKSPACE_MODE, "base": {"type": "string", "maxLength": projects.BASE_MAX_CHARS},
    "execution_host": {"type": "string", "minLength": 1}},
    ["requirement"], closed=True), "oneOf": [{"required": ["project_id"]}, {"required": ["project"]}]}
RESULTS = {}
OPERATIONS = (Operation(
    "tasks.create", "POST", "/api/v1/tasks/create", "Create a ready task in an existing or new project.",
    "Create a ready task in an existing or new project. Full configuration is preserved; "
    "a client creating a new project must confirm in the same session.",
    REQUEST, _object({"task_id": _STR, "status": _STR, "created_at": _STR,
                      "project_id": _STR, "workspace": WORKSPACE_CHECK,
                      "execution_host": _NULL_STR},
                     ["task_id", "status", "created_at", "project_id", "workspace"]),
    risk="write", confirms=True,
    audit_operator=False),
    Operation("tasks.create_draft", "POST", "/api/v1/tasks/create_draft",
              "Create a draft task in an existing project.",
              "Create a draft task in an existing project. Work mode must be enabled. "
              "A draft may have no requirement and never starts automatically. An optional task_manager_profile_id "
              "is validated before creation; task_manager_profile returns the effective selection and choices.",
              _object({"project_id": {"type": "string", "minLength": 1}, "title": _STR,
                       "work_dir": _STR, "workspace_mode": WORKSPACE_MODE,
                       "base": {"type": "string", "maxLength": projects.BASE_MAX_CHARS},
                       "task_manager_profile_id": {"type": ["string", "null"], "minLength": 1}},
                      ["project_id"], closed=True),
              _object({"task_id": _STR, "status": _STR, "created_at": _STR,
                       "project_id": _STR, "workspace": WORKSPACE_CHECK, "task_manager_profile": PROFILE_VIEW}),
              risk="write", operator_only=True,
              level=ActionLevel.INSIDE),  # writes only Looper's own task rows
)


async def impact(server, operation, arguments, principal, headers):
    return await answered(_impact(arguments))


async def _impact(arguments):
    # Validate without creating rows before registering a client's confirmation.
    new_project = "project" in arguments
    if new_project:
        fields = projects._project_fields(arguments["project"], update=False)
        execution = ProjectExecution.from_row(fields.get("execution"))
    else:
        fields = await projects._existing_project(arguments["project_id"])
        execution = ProjectExecution.from_row(fields)
    selected = arguments.get("workflow", fields.get("default_workflow"))
    workflow = None
    if selected and selected != "none":
        row = await db_workflows.get(selected)
        if row is None:
            raise OpError(ErrorCode.INVALID, f"no workflow {selected!r}")
        try:
            workflow = workflows.Workflow.from_row(row).snapshot()
        except workflows.WorkflowError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    if not new_project and not workflow:
        return None
    await answered(projects._profile_overrides(arguments.get("profile_overrides")))
    if arguments.get("advisor_profile_id"):
        from ..advisor_profile import prepare_task_advisor_on_create

        await prepare_task_advisor_on_create(execution.view(), arguments.get("advisor_profile_id"))
    default_dir = fields.get("work_dir", "")
    root = projects.projects_root()
    if not default_dir and root and not (arguments.get("work_dir") or "").strip():
        work_dir = "项目默认目录"  # The core allocates and checks it only after confirmation.
    else:
        work_dir = projects._task_work_dir(arguments.get("work_dir"), default_dir)
        await answered(projects.task_workspace(
            arguments, work_dir=work_dir, named=bool(arguments.get("work_dir", "").strip()), project_dir=default_dir,
            project_mode=execution.task_mode))
    shown_default = default_dir or (f"由 {root} 自动分配" if root else "无")
    effect = (f"新建项目「{fields['name']}」（默认目录 {shown_default}），并在里面创建任务（工作目录 {work_dir}）。"
              if new_project else f"在项目「{fields['name']}」里创建任务（工作目录 {work_dir}）。")
    submitted = arguments.get("project", {})
    if workflow:
        execution_row = execution.view()
        if workflow.get("budget_usd") is not None:
            execution_row["task_budget_usd"] = workflow["budget_usd"]
        execution = ProjectExecution.from_row(execution_row).overlaid(workflow)
        effect += f"\n- 工作流：{workflow['name']}（{workflow['key']}）"
        submitted = execution.view()
    return effect + "\n" + _execution_impact(execution, submitted)


def _execution_impact(execution: ProjectExecution, submitted: dict) -> str:
    """Disclose effective controls in schema order, without resolving dynamic agent settings."""
    values = {
        "task_budget_usd": ("每任务花费上限，USD", "无上限" if execution.task_budget_usd is None
                            else format_usd(execution.task_budget_usd)),
        "task_budget_action": ("到达上限后的动作", "wrap_up（Planner 总结一轮后结束）"
                               if execution.on_task_budget.value == "wrap_up" else "fail（立即失败）"),
        "supervise_interval_seconds": ("监督间隔秒，0 为关闭", execution.supervise_interval_seconds
                                       if execution.supervise_interval_seconds is not None else "继承 Planner 配置"),
        "review_policy": ("步骤评审", "all（每步须通过评审）" if execution.review_all else "planner（由 Planner 决定）"),
        "distill_lessons": ("经验沉淀", execution.distill_lessons.value),
        "memory_lessons": ("项目任务经验设置", execution.memory_lessons.value if execution.memory_lessons else "off"),
        "step_workspaces": ("并行步骤工作区", "worktree" if execution.isolate_steps else "shared"),
        "workspace_links": ("worktree 链接回原目录的相对路径", ", ".join(execution.link_paths) or "无"),
        "verification_paths": ("验证 checkout 额外复制的忽略路径", ", ".join(execution.verification_paths or ()) or "无"),
        "max_step_retries": ("每步重试次数", execution.step_retries),
        "planner_roles": ("Planner 定义步骤角色", execution.roles_on),
        "dependency_conditions": ("Planner 组合步骤就绪条件", execution.conditions_on),
        "wait_commands": ("等待步骤以服务端用户身份执行 shell 命令", execution.wait_commands_on),
        "role_text_max_chars": ("角色提示词及 harness 各自的字符上限", execution.role_text_limit),
        "user_gates": ("Planner 向用户发起决策门", execution.gates_on),
        "gate_reminder_hours": ("用户门提醒间隔小时，0 为关闭", execution.gate_reminder_interval_hours),
        "agent_room": ("agent 互发消息与咨询", execution.room_on),
        "task_workspaces": ("项目任务工作区", execution.task_mode.value),
        "operator_notes": ("只读访问操作者目录笔记", execution.notes_on),
        "vault": ("知识库工具访问", execution.vault_on),
    }
    room_labels = {
        "room_post_per_minute": "每个 run 每分钟消息数", "room_broadcasts_per_run": "每个 run 广播次数",
        "room_message_max_chars": "每条消息字符上限", "room_messages_per_task": "每任务房间消息上限",
        "room_ping_pong_rounds": "双席位互发消息后通知 Planner 的轮数", "room_wait_max_seconds": "收件箱最长等待秒数",
        "room_consult_budget_usd": "每次咨询花费上限，USD", "room_consult_timeout_seconds": "每次咨询超时秒数",
        "room_consults_per_task": "每任务咨询次数，0 为转交 Planner",
    }
    limits = execution.room_limits
    for field, label in room_labels.items():
        value = getattr(limits, field.removeprefix("room_"))
        values[field] = (label, format_usd(value) if field == "room_consult_budget_usd" else value)
    advisor = execution.advisor_limits
    unlimited = "不限（只告警）"
    values.update({
        "advisor": ("Planner 请教 advisor", execution.advisor_on),
        "advisor_consult_budget_usd": ("每次请教花费上限，USD", format_usd(advisor.consult_budget_usd)),
        "advisor_budget_usd": ("每任务请教总花费上限，USD",
                               unlimited if advisor.budget_usd is None else format_usd(advisor.budget_usd)),
        "advisor_consults_per_task": ("每任务请教次数", unlimited if advisor.consults_per_task is None
                                      else advisor.consults_per_task),
        "advisor_consults_per_step": ("每步请教次数", unlimited if advisor.consults_per_step is None
                                      else advisor.consults_per_step),
        "advisor_fallback_profile": ("advisor 的备用 Profile（第一期不用）", execution.advisor_fallback_profile or "无"),
        "advisor_internal_domains": ("请教包里算作 URL 的内部域名",
                                     ", ".join(execution.advisor_internal_domains or ()) or "无"),
    })
    values["subagents"] = ("Planner 和 Worker 派只读 explorer（产生模型费用）", execution.subagents == "on")
    subagent_labels = {
        "subagent_budget_usd": "每个子 agent 预算，USD；默认跟随 explorer 角色，再默认 0.50",
        "subagent_task_budget_usd": "每任务子 agent 总预算，USD",
        "subagents_per_run": "每次运行最多派出的子 agent 数",
        "subagents_per_task": "每任务最多派出的子 agent 数",
    }
    for field, (_, _, default, _) in (SUBAGENT_BUDGETS | SUBAGENT_COUNTS).items():
        value = getattr(execution, field)
        values[field] = (subagent_labels[field], default if value is None else value)
    lines = []
    for field in FIELDS:
        if field == "memory_lessons" and field not in submitted:
            continue
        if field in SUBAGENT_FIELDS and field not in submitted:
            continue
        label, value = values[field]
        if isinstance(value, bool):
            value = "on" if value else "off"
        default = "（默认）" if submitted.get(field) in (None, "") and field != "supervise_interval_seconds" else ""
        lines.append(f"- {field}（{label}）：{value}{default}")
    return "\n".join(lines)


async def _resolve_v1_manager_id(arguments: dict) -> str:
    project_id = arguments.get("project_id") or None
    explicit = arguments.get("manager_id")
    if explicit is not None:
        target_id = explicit.strip()
        if not target_id:
            raise OpError(ErrorCode.INVALID, "manager_id must be a nonempty Manager id")
        manager = await db_managers.get_manager(target_id, include_deleted=True)
        if manager is None or manager.get("deleted_at") is not None:
            raise OpError(ErrorCode.INVALID, f"manager_id {target_id!r} does not exist or was deleted")
        if not manager.get("enabled"):
            raise OpError(ErrorCode.INVALID, f"manager_id {target_id!r} is disabled; enable the Manager first")
        if (manager.get("task_scope") == "projects"
                and (project_id is None or project_id not in (manager.get("scope_project_ids") or ()))):
            raise OpError(
                ErrorCode.FORBIDDEN,
                f"manager_id {target_id!r} is scoped to other projects and cannot handle this project",
            )
        return target_id
    default_mid: str | None = None
    if project_id:
        project = await db_projects.get_project(project_id)
        default_mid = project.get("default_manager_id") if project else None
    elif isinstance(arguments.get("project"), dict):
        raw = arguments["project"].get("default_manager_id")
        default_mid = raw.strip() if isinstance(raw, str) and raw.strip() else None
    if default_mid:
        manager = await db_managers.get_manager(default_mid, include_deleted=True)
        if (manager is not None and manager.get("deleted_at") is None and manager.get("enabled")
                and (manager.get("task_scope") != "projects"
                     or (project_id is not None and project_id in (manager.get("scope_project_ids") or ())))):
            return default_mid
    return "manager"


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "tasks.create_draft":
        if not task_conversations_settings.enabled():
            raise OpError(ErrorCode.CONFLICT, "work mode is off (tasks.conversations.enabled)")
        profile_id = arguments.get("task_manager_profile_id")
        # An early refusal, before anything is created (no choice: the role default must be one the task Manager
        # can run on); a chosen profile's decision that counts is made again under the lock.
        await task_manager_settings.validate_task_manager_profile(profile_id)
        target_manager_id = await _resolve_v1_manager_id(arguments)
        result = await answered(projects.create_task_core(
            arguments, draft=True, task_fields={
                "manager_id": target_manager_id,
                "client_id": principal.client_id,
                "initiator": "operator" if principal.kind == "operator" else "client",
            }))
        if profile_id:
            try:
                # Only the re-read and the write run under the registry lock a runtime move of the profile takes
                # (see ``selection_lock``), on the connection that holds it: the draft's creation (a workspace, a
                # project row) must not hold it, and a second pool connection must not be waited for while holding it.
                async with selection_lock() as locked:
                    await task_manager_settings.validate_task_manager_profile(profile_id, pool=locked)
                    await agent_setting_layers.set_task_layer(
                        result["task_id"], profiles={"task_manager": profile_id}, pool=locked)
            except Exception:
                # The profile stopped being fit between the early check and the lock: no draft is left behind.
                try:
                    await answered(server._delete_task(result["task_id"]))
                except Exception:
                    logger.warning("task %s: could not remove the draft whose profile choice was refused",
                                   result["task_id"], exc_info=True)
                raise
        view = await task_manager_settings.task_manager_profile_get(await tasks.get_task(result["task_id"]))
        return {**{key: result[key] for key in ("task_id", "status", "created_at", "project_id", "workspace")},
                "task_manager_profile": view}
    chosen = await answered(projects._profile_overrides(arguments.get("profile_overrides")))
    target_manager_id = await _resolve_v1_manager_id(arguments)
    effective_arguments = dict(arguments)
    effective_config = dict(arguments.get("config") or {})
    confirmed_host: str | None = None
    requested_host = arguments.get("execution_host")
    if isinstance(requested_host, str) and requested_host.strip():
        from .. import remote_exec

        resolved_target = await remote_exec.resolve_execution_host(on_host=requested_host.strip())
        confirmed_host = resolved_target.name
        effective_config["execution_host"] = confirmed_host
        effective_arguments["config"] = effective_config
    result = await answered(projects.create_task_core(
        effective_arguments, profiles=chosen, task_fields={
            "manager_id": target_manager_id,
            "client_id": principal.client_id,
            "initiator": "operator" if principal.kind == "operator" else "client",
        }))
    stored = await tasks.get_task(result["task_id"])
    profiles = await agent_setting_layers.profile_overrides(result["task_id"])
    expected = {"requirement": arguments["requirement"].strip(), "config": effective_config,
                "goal_id": arguments.get("goal_id", ""), "project_id": result["project_id"],
                "workspace_dir": result["work_dir"], "workspace_mode": result["workspace"]["requested_mode"],
                "workspace_base": arguments.get("base", "").strip(), "manager_id": target_manager_id,
                "client_id": principal.client_id}
    if (stored is None or any(stored[key] != value for key, value in expected.items())
            or {role: profile["id"] for role, profile in profiles.items()} != {
                **chosen, **(stored.get("workflow") or {}).get("profiles", {})}):
        raise OpError(ErrorCode.UNAVAILABLE, "the created task could not be verified; refresh tasks before retrying")
    response = {"task_id": stored["id"], "status": stored["status"], "created_at": stored["created_at"],
                "project_id": stored["project_id"], "workspace": result["workspace"]}
    if confirmed_host is not None:
        response["execution_host"] = confirmed_host
    return response
