import { startRealtimeTopic } from "@/lib/polling";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  Archive,
  ArchiveRestore,
  ArrowRight,
  Trash2,
  RefreshCw,
  Clock,
  CheckCircle2,
  AlertCircle,
  Loader2,
  Play,
  Pause,
  Plus,
  RotateCcw,
  Settings2,
  Folder,
  MessageCircleQuestionMark,
  X,
} from "lucide-react";
import { FailedChecksLine } from "@/components/failed-checks-line";
import { TaskChatEntry, useTaskChatTargets } from "@/components/task-chat-entry";
import { TaskAgentsToggleButton, TaskAgentsTree } from "@/components/work-task-agents";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  fetchSchedule,
  fetchManagers,
  fetchTasks,
  deleteTask,
  stopTask,
  startTask,
  startReadyTask,
  createTask,
  READY_LABEL,
  READY_STATUS,
  isActiveTask,
  isTaskGroup,
  TASK_GROUPS,
  type TaskGroup,
  type TaskInfo,
  type TaskRole,
  type ManagerInfo,
} from "@/lib/api";
import { waitForTaskInactive } from "@/lib/task-stop-wait";
import { callV1, V1Error } from "@/lib/v1";
import { resolveLocale, useLocale, type Locale } from "@/lib/i18n";
import { useProjects } from "@/lib/use-projects";
import { fetchModelUses, type ModelUseCompatibleProfile } from "@/lib/api-model-uses";
import { AgentProfileSelect } from "@/components/agent-profiles";
import { ScheduledBadge } from "@/components/scheduled-badge";
import { AGENT_PROFILE } from "@/lib/settings-pages";
import { formatUsd } from "@/lib/usage";
import { ProjectBackgroundField, backgroundTooLong } from "@/components/project-background-field";
import { TaskWorkspaceField, type WorkspaceChoice } from "@/components/task-workspace-field";
import { RemoteHostPicker } from "@/components/remote-host-picker";
import { WorkflowField, useWorkflows } from "@/components/workflows";
import { TaskDetailRoute } from "./task-detail";
import { TaskBoardPage } from "./task-board";

// Chip order only; the backend defines the statuses each filter covers and counts them.
const STATUS_FILTERS = [
  "all", "init", "running", "waiting", "waiting_user", "awaiting_budget", "pending", "completed", "failed", "cancelled", "stopped",
] as const;
type StatusFilter = (typeof STATUS_FILTERS)[number];
type StatusChip = Exclude<StatusFilter, "all">;

/** Shown when the address has neither `status` nor `group` nor `schedule`. Change this to change the page's default view. */
export const DEFAULT_STATUS_FILTERS = ["init", "running", "waiting", "waiting_user", "awaiting_budget", "pending"] as const satisfies readonly StatusChip[];

const STATUS_CHIPS: readonly StatusChip[] = STATUS_FILTERS.filter((name): name is StatusChip => name !== "all");

/** Task statuses that support one-click archiving (including stopped). */
export const ARCHIVABLE_TASK_STATUSES = new Set(["stopped", "draft", "init", "failed", "cancelled", "completed"]);

async function archiveTaskRequest(taskId: string, signal?: AbortSignal): Promise<void> {
  try {
    await callV1("/api/v1/tasks/archive", { task_id: taskId }, { signal });
  } catch (err) {
    if (err instanceof V1Error && err.status === 404) {
      await callV1("/api/v1/tasks/done", { task_id: taskId }, { signal });
      return;
    }
    throw err;
  }
}

async function unarchiveTaskRequest(taskId: string, signal?: AbortSignal): Promise<void> {
  await callV1("/api/v1/tasks/unarchive", { task_id: taskId }, { signal });
}

async function fetchArchivedTasksList(signal?: AbortSignal): Promise<TaskInfo[]> {
  try {
    const result = await callV1<TaskInfo[] | { tasks?: TaskInfo[]; items?: TaskInfo[] }>(
      "/api/v1/tasks/archived_list",
      {},
      { signal },
    );
    if (Array.isArray(result)) return result;
    if (result && typeof result === "object") {
      if ("tasks" in result && Array.isArray(result.tasks)) return result.tasks;
      if ("items" in result && Array.isArray(result.items)) return result.items;
    }
    return [];
  } catch {
    return [];
  }
}

const TASK_GROUP_ZH: Record<TaskGroup, string> = {
  needs_you: "待你处理",
  in_progress: "进行中",
  ready: "就绪",
  attention: "需关注",
  completed: "已完成",
  cancelled: "已取消",
  other: "其他",
};

function groupLabel(group: { id: TaskGroup; label: string }, locale: Locale): string {
  return locale === "zh" ? TASK_GROUP_ZH[group.id] ?? group.label : group.label;
}

function statusBadge(status: string, label?: string, locale: Locale = resolveLocale()) {
  const isZh = locale === "zh";
  switch (status) {
    case "waiting":
      return <Badge variant="outline">{label ?? (isZh ? "等待中" : "Waiting")}</Badge>;
    case "running":
      return <Badge variant="default">{label ?? (isZh ? "运行中" : "Running")}</Badge>;
    case "pending":
      return <Badge variant="warning">{label ?? (isZh ? "排队中" : "Pending")}</Badge>;
    case "completed":
      return <Badge variant="success">{label ?? (isZh ? "已完成" : "Completed")}</Badge>;
    case "failed":
      return <Badge variant="destructive">{label ?? (isZh ? "失败" : "Failed")}</Badge>;
    case "cancelled":
      return <Badge variant="outline">{label ?? (isZh ? "已取消" : "Cancelled")}</Badge>;
    case "stopped":
      return <Badge variant="warning">{label ?? (isZh ? "已停止" : "Stopped")}</Badge>;
    case READY_STATUS:
      return <Badge variant="outline">{label ?? (isZh ? "就绪" : READY_LABEL)}</Badge>;
    case "executing":
      return <Badge variant="default">{label ?? (isZh ? "执行中" : "Executing")}</Badge>;
    case "awaiting_budget":
      return <Badge variant="warning">{label ?? "等你决定花费"}</Badge>;
    case "waiting_user":
      return <Badge variant="warning">{label ?? (isZh ? "等你回复" : "Waiting for you")}</Badge>;
    case "handing_back":
      return <Badge variant="outline">{label ?? (isZh ? "交回中" : "Handing back")}</Badge>;
    default:
      return <Badge variant="outline">{label ?? status}</Badge>;
  }
}

function statusIcon(status: string) {
  switch (status) {
    case "running":
    case "executing":
    case "assigned":
      return <Loader2 className="h-4 w-4 animate-spin text-primary" />;
    case "pending":
      return <Clock className="h-4 w-4 text-warning" />;
    case "completed":
      return <CheckCircle2 className="h-4 w-4 text-success" />;
    case "failed":
      return <AlertCircle className="h-4 w-4 text-destructive" />;
    case "stopped":
      return <Pause className="h-4 w-4 text-warning" />;
    case "awaiting_budget":
    case "waiting_user":
      return <MessageCircleQuestionMark className="h-4 w-4 text-warning" />;
    case READY_STATUS:
      return <Settings2 className="h-4 w-4 text-muted-foreground" />;
    default:
      return <Clock className="h-4 w-4 text-muted-foreground" />;
  }
}

/** Task status icon and badge; a caller may supply its own display wording. */
export function TaskStatusMark({ status, label }: { status: string; label?: string }) {
  const { locale } = useLocale();
  return (
    <span className="inline-flex items-center gap-1.5">
      {statusIcon(status)}
      {statusBadge(status, label, locale)}
    </span>
  );
}

const RESTARTABLE_STATUSES = ["stopped", "failed", "cancelled", READY_STATUS];

/** A status filter's name. */
function filterLabel(filter: string, locale: Locale = resolveLocale()): string {
  if (locale === "zh") {
    switch (filter) {
      case READY_STATUS:
        return "就绪";
      case "running":
        return "运行中";
      case "waiting":
        return "等待中";
      case "waiting_user":
        return "等你回复";
      case "awaiting_budget":
        return "等你决定花费";
      case "pending":
        return "排队中";
      case "completed":
        return "已完成";
      case "failed":
        return "失败";
      case "cancelled":
        return "已取消";
      case "stopped":
        return "已停止";
      default:
        return filter;
    }
  }
  if (filter === READY_STATUS) return "Ready";
  if (filter === "awaiting_budget") return "等你决定花费";
  if (filter === "waiting_user") return "Waiting for you";
  return filter.charAt(0).toUpperCase() + filter.slice(1);
}

function formatTime(iso: string | null | undefined, locale: Locale = resolveLocale()): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "—";
  return d.toLocaleString(locale === "zh" ? "zh-CN" : undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function durationLabel(
  created: string | null | undefined,
  completed: string | null | undefined,
  locale: Locale = resolveLocale(),
): string | null {
  if (!created || !completed) return null;
  const ms = new Date(completed).getTime() - new Date(created).getTime();
  if (isNaN(ms) || ms < 0) return null;
  if (ms < 1000) return `${ms}ms`;
  const sec = Math.round(ms / 1000);
  const isZh = locale === "zh";
  if (sec < 60) return isZh ? `${sec}秒` : `${sec}s`;
  const min = Math.floor(sec / 60);
  const rem = sec % 60;
  if (isZh) return rem > 0 ? `${min}分${rem}秒` : `${min}分`;
  return rem > 0 ? `${min}m ${rem}s` : `${min}m`;
}

/** The create form's project choice that reveals the new-project fields. */
const NEW_PROJECT = "__new__";

const TASK_ROLES: { id: TaskRole; label: string; zhLabel: string }[] = [
  { id: "planner", label: "Planner", zhLabel: "规划者" },
  { id: "worker", label: "Worker", zhLabel: "执行者" },
  { id: "reviewer", label: "Reviewer", zhLabel: "评审者" },
];

type ProfileChoice = Partial<Record<TaskRole, string>>;

/** The Agent Profile of each of the task's roles: from the settings (nothing chosen), or one for this task. */
function TaskProfilesField({
  value,
  onChange,
  fixed = {},
  advisorOn = false,
  advisorProfile = "",
  onAdvisorChange,
  advisorProfiles = [],
}: {
  value: ProfileChoice;
  fixed?: ProfileChoice;
  onChange: (value: ProfileChoice) => void;
  advisorOn?: boolean;
  advisorProfile?: string;
  onAdvisorChange?: (profileId: string) => void;
  advisorProfiles?: ModelUseCompatibleProfile[];
}) {
  const { tx, isZh } = useLocale();
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-medium text-muted-foreground">{tx("智能体配置", AGENT_PROFILE.plural)}</legend>
      <div className="grid grid-cols-[auto_minmax(0,1fr)] items-start gap-x-3 gap-y-2">
        {TASK_ROLES.map((role) => (
          <div key={role.id} className="contents">
            <label htmlFor={`new-task-profile-${role.id}`} className="pt-2 text-xs text-muted-foreground">
              {isZh ? role.zhLabel : role.label}
            </label>
            <AgentProfileSelect
              id={`new-task-profile-${role.id}`}
              value={fixed[role.id] ?? value[role.id] ?? ""}
              disabled={!!fixed[role.id]}
              onChange={(profile) => onChange({ ...value, [role.id]: profile })}
              emptyLabel={tx("跟随全局设置", "From settings")}
              roles={[role.id]}
              className="w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50"
            />
          </div>
        ))}
        {advisorOn && (
          <div className="contents" data-create-advisor-row="true">
            <label htmlFor="new-task-profile-advisor" className="pt-2 text-xs text-muted-foreground">
              {tx("顾问", "Advisor · 顾问")}
            </label>
            <select
              id="new-task-profile-advisor"
              value={advisorProfile}
              onChange={(e) => onAdvisorChange?.(e.target.value)}
              className="w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50"
            >
              <option value="">{tx("等待规划者初始化", "Wait for Planner initialization / 等待规划者初始化")}</option>
              {advisorProfiles.map((item) => (
                <option key={item.profile_id} value={item.profile_id} disabled={!item.compatible}>
                  {item.compatible || item.reasons.length === 0
                    ? item.name
                    : isZh
                      ? `${item.name}（不兼容：${item.reasons.join("、")}）`
                      : `${item.name} (incompatible: ${item.reasons.join(", ")})`}
                </option>
              ))}
            </select>
          </div>
        )}
      </div>
      <p className="text-xs text-muted-foreground">
        {isZh ? (
          <>
            可选。指定的智能体配置仅在当前任务中覆盖该项目配置与「设置 → 角色」默认值。
            {advisorOn && " 顾问留空时，将由规划者从兼容配置中自动初始化。"}
          </>
        ) : (
          <>
            Optional. A chosen {AGENT_PROFILE.name} runs that role for this task only, over the project&apos;s{" "}
            {AGENT_PROFILE.plural} and Settings → Roles.
            {advisorOn && " Leave Advisor empty to let the Planner initialize it from compatible profiles."}
          </>
        )}
      </p>
    </fieldset>
  );
}

interface TasksPageProps {
  sub?: string;
  /** "project=<id>" filters the list by project, "group=<group>" by a task group (the Dashboard's counts),
   * "schedule=<id>" by the schedule that created the tasks. */
  query?: string;
  onNavigate?: (sub: string, query?: string) => void;
}

function filterQuery(project: string, group: TaskGroup | null, schedule = "", status: string | null = null, manager = "", search = "", includeScheduled = false): string {
  const query = new URLSearchParams();
  if (project) query.set("project", project);
  if (group) query.set("group", group);
  if (schedule) query.set("schedule", schedule);
  if (status) query.set("status", status);
  if (manager) query.set("manager", manager);
  if (search) query.set("query", search);
  if (includeScheduled) query.set("scheduled", "include");
  return query.toString();
}

/** No `status` is the default selection, unless a group or a schedule is set: those links list every task.
 * `all` and a list that names nothing known are every task. */
function parseStatuses(param: string | null, scoped: boolean): StatusChip[] {
  if (param === null) return scoped ? [] : [...DEFAULT_STATUS_FILTERS];
  if (param.trim() === "all") return [];
  const wanted = new Set(param.split(",").map((part) => part.trim()).filter(Boolean));
  return STATUS_CHIPS.filter((name) => wanted.has(name));
}

function isDefaultSelection(selected: readonly StatusChip[]): boolean {
  return selected.length === DEFAULT_STATUS_FILTERS.length
    && selected.every((name, index) => name === DEFAULT_STATUS_FILTERS[index]);
}

/** `all` clears the selection, and is omitted on a group or schedule link so the address stays as it was.
 * The default selection is omitted so a link without `status` stays the default. */
function encodeStatuses(selected: readonly StatusChip[], scoped: boolean): string | null {
  if (selected.length === 0) return scoped ? null : "all";
  if (!scoped && isDefaultSelection(selected)) return null;
  return selected.join(",");
}

/** Whether task `a` comes after `b` in the list (newest first: by creation, then id). */
function isOlder(a: TaskInfo, b: TaskInfo): boolean {
  const at = Date.parse(a.created_at);
  const bt = Date.parse(b.created_at);
  return at < bt || (at === bt && a.task_id < b.task_id);
}

/** The newest page read again, then the tasks of the older pages already shown that come after it. */
function withOlder(newest: TaskInfo[], current: TaskInfo[]): TaskInfo[] {
  const last = newest[newest.length - 1];
  if (!last) return newest;
  const shown = new Set(newest.map((t) => t.task_id));
  return [...newest, ...current.filter((t) => !shown.has(t.task_id) && isOlder(t, last))];
}

function isTaskStillActiveError(err: unknown): boolean {
  return err instanceof V1Error && err.code === "task_active";
}

export function TasksPage({ sub, query, onNavigate }: TasksPageProps) {
  const { locale, tx, isZh } = useLocale();
  const params = new URLSearchParams(query || "");
  const projectFilter = params.get("project") || "";
  const groupParam = params.get("group");
  const groupFilter = isTaskGroup(groupParam) ? groupParam : null;
  const group = TASK_GROUPS.find((g) => g.id === groupFilter) ?? null;
  const scheduleFilter = params.get("schedule") || "";
  const managerFilter = params.get("manager") || "";
  const searchFilter = params.get("query") || "";
  const isBoardView = params.get("view") === "board";
  const [newExecutionHost, setNewExecutionHost] = useState("");
  // A group or schedule link with no status lists every task. `scheduled=include` does not.
  const statusScope = Boolean(groupFilter) || scheduleFilter !== "";
  const selected = parseStatuses(params.get("status"), statusScope);
  const encodedStatus = encodeStatuses(selected, statusScope);
  // Tasks agent schedules created are hidden unless "scheduled=include"; a schedule's own list shows them.
  const includeScheduled = params.get("scheduled") === "include";
  const hideScheduled = !includeScheduled && !scheduleFilter;
  const listKey = filterQuery(projectFilter, groupFilter, scheduleFilter, encodedStatus, managerFilter, searchFilter, includeScheduled);
  const [managers, setManagers] = useState<ManagerInfo[] | null>(null);
  const [managerError, setManagerError] = useState("");
  useEffect(() => {
    let alive = true;
    fetchManagers().then((rows) => {
      if (alive) setManagers(rows);
    }).catch((err) => {
      if (alive) setManagerError(err.message);
    });
    return () => { alive = false; };
  }, []);
  const selectedManager = managers?.find((manager) => manager.id === managerFilter);
  const managerMissing = !!managerFilter && managers !== null && !selectedManager;
  const showManagerFilter = !!managerFilter || !!managers?.some((manager) => !manager.builtin);
  const { projects, projectsRoot, reload: reloadProjects } = useProjects();
  const selectedProject = projects?.find((p) => p.project_id === projectFilter) ?? null;
  // A filter for a project the list does not hold yet (just created elsewhere) is
  // reported missing only after a fresh load confirms it.
  const projectMissing = !!projectFilter && !!projects && !selectedProject;
  const [confirmedMissing, setConfirmedMissing] = useState("");
  useEffect(() => {
    if (!projectMissing) return;
    let alive = true;
    reloadProjects().then(() => {
      if (alive) setConfirmedMissing(projectFilter);
    });
    return () => {
      alive = false;
    };
  }, [projectMissing, projectFilter, reloadProjects]);
  const [tasks, setTasks] = useState<TaskInfo[]>([]);
  // The list the last finished load was for; anything else is still loading.
  const [loadedFor, setLoadedFor] = useState<string | null>(null);
  const loading = loadedFor !== listKey;
  const [error, setError] = useState("");
  const [actionError, setActionError] = useState("");
  /** Continues the list (null at its end), and how many tasks each status holds under the URL's filters. */
  const [nextBefore, setNextBefore] = useState<string | null>(null);
  const [counts, setCounts] = useState<Record<string, number>>({});
  /** How many tasks "Hide tasks from schedules" leaves out under the URL's filters. */
  const [hiddenScheduled, setHiddenScheduled] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  /** Whether older pages were loaded for the list `key`: a refresh then keeps them below the newest page. */
  const older = useRef({ key: "", loaded: false });
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);
  /** The task whose Start over waits for its confirmation: it deletes the task's steps and plan. */
  const [confirmStartOver, setConfirmStartOver] = useState<string | null>(null);
  const [expandedAgentTaskIds, setExpandedAgentTaskIds] = useState<Record<string, boolean>>({});
  const [archivedIds, setArchivedIds] = useState<Set<string>>(() => new Set());
  const [localArchivedTasks, setLocalArchivedTasks] = useState<Record<string, TaskInfo>>({});
  const [showArchived, setShowArchived] = useState(false);
  const [remoteArchivedTasks, setRemoteArchivedTasks] = useState<TaskInfo[]>([]);
  const [loadingArchived, setLoadingArchived] = useState(false);
  const pendingRef = useRef<Set<string>>(new Set());
  const [pendingTaskIds, setPendingTaskIds] = useState<Set<string>>(() => new Set());
  const actionsAbort = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    actionsAbort.current = controller;
    return () => {
      controller.abort();
      actionsAbort.current = null;
    };
  }, []);
  const beginTaskAction = (taskId: string): boolean => {
    if (pendingRef.current.has(taskId)) return false;
    pendingRef.current.add(taskId);
    setPendingTaskIds(new Set(pendingRef.current));
    return true;
  };
  const endTaskAction = (taskId: string) => {
    if (!pendingRef.current.delete(taskId)) return;
    setPendingTaskIds(new Set(pendingRef.current));
  };
  const [showCreate, setShowCreate] = useState(false);
  const [newReq, setNewReq] = useState("");
  const [newWorkDir, setNewWorkDir] = useState("");
  const [newWorkspace, setNewWorkspace] = useState<WorkspaceChoice>({ mode: "", base: "" });
  const [newProject, setNewProject] = useState("");
  const [newProjectName, setNewProjectName] = useState("");
  const [newProjectDir, setNewProjectDir] = useState("");
  const [newProjectDesc, setNewProjectDesc] = useState("");
  const [newProjectBackground, setNewProjectBackground] = useState("");
  const workflows = useWorkflows();
  const [newWorkflow, setNewWorkflow] = useState<string | null>(null);
  const workflowKey = newWorkflow ?? projects?.find((p) => p.project_id === newProject)?.default_workflow ?? "none";
  const fixedProfiles = workflows.rows.find((w) => w.key === workflowKey)?.profiles ?? {};
  const [newProfiles, setNewProfiles] = useState<ProfileChoice>({});
  const [newAdvisorProfile, setNewAdvisorProfile] = useState("");
  const [advisorCompatible, setAdvisorCompatible] = useState<ModelUseCompatibleProfile[]>([]);
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState("");
  const [scheduleNames, setScheduleNames] = useState<Record<string, string>>({});
  const [taskPath, taskQuery = ""] = (sub || "").split("?");
  const selectedTaskId = taskPath ? decodeURIComponent(taskPath) : null;
  const chatAvailability = useTaskChatTargets(!selectedTaskId);
  const taskParams = new URLSearchParams(taskQuery || query || "");
  if (taskQuery && query) {
    const extra = new URLSearchParams(query);
    extra.forEach((v, k) => {
      if (!taskParams.has(k)) taskParams.set(k, v);
    });
  }
  const gateStep = taskParams.get("gate");
  const tabParam = taskParams.get("tab");
  const focusStep = taskParams.get("step");
  const roomFilter = taskParams.get("filter");
  const roomRole = taskParams.get("role");
  // The list's filter, so leaving a task's detail returns to the list it was opened from.
  const listQuery = useRef("");
  useEffect(() => {
    if (!sub) listQuery.current = query || "";
  }, [sub, query]);
  const setSelectedTaskId = (id: string | null) =>
    id ? onNavigate?.(id) : onNavigate?.("", listQuery.current);
  const setProjectFilter = (id: string) => onNavigate?.("", filterQuery(id, groupFilter, scheduleFilter, encodedStatus, managerFilter, searchFilter, includeScheduled));
  const clearGroup = () => onNavigate?.("", filterQuery(projectFilter, null, scheduleFilter, encodedStatus, managerFilter, searchFilter, includeScheduled));
  const clearSchedule = () => onNavigate?.("", filterQuery(projectFilter, groupFilter, "", encodedStatus, managerFilter, searchFilter, includeScheduled));
  const setStatuses = (next: readonly StatusChip[]) =>
    onNavigate?.("", filterQuery(projectFilter, groupFilter, scheduleFilter, encodeStatuses(next, statusScope), managerFilter, searchFilter, includeScheduled));
  const toggleStatus = (name: StatusChip) => {
    const next = selected.length === 0
      ? [name]
      : selected.includes(name)
        ? selected.filter((item) => item !== name)
        : STATUS_CHIPS.filter((item) => selected.includes(item) || item === name);
    setStatuses(next);
  };
  const setHideScheduled = (hide: boolean) =>
    onNavigate?.("", filterQuery(projectFilter, groupFilter, scheduleFilter, encodedStatus, managerFilter, searchFilter, !hide));
  const setManagerFilter = (id: string) => onNavigate?.("", filterQuery(projectFilter, groupFilter, scheduleFilter, encodedStatus, id, searchFilter, includeScheduled));

  // A fresh identity also rejects an old A response after navigating A → B → A.
  // Keep its cursor synchronous so pending pages see a refresh's boundary before React renders.
  const currentFilter = useRef<{ key: string; before: string | null } | null>(null);
  useLayoutEffect(() => {
    currentFilter.current = { key: listKey, before: null };
    return () => { currentFilter.current = null; };
  }, [listKey]);
  const latestRefresh = useRef(0);
  const appliedRefresh = useRef(0);

  const filters = {
    projectId: projectFilter || undefined,
    managerId: managerFilter || undefined,
    query: searchFilter || undefined,
    group: groupFilter ?? undefined,
    scheduleId: scheduleFilter || undefined,
    ...(selected.length > 1 ? { statuses: [...selected] } : {}),
    ...(selected.length === 1 ? { status: selected[0] } : {}),
    excludeScheduled: hideScheduled || undefined,
  };

  /** Read the newest page again; older pages loaded for this list stay below it. */
  const load = (signal?: AbortSignal) => {
    const requested = listKey;
    const filterRequest = currentFilter.current;
    if (filterRequest?.key !== requested) return;
    const refresh = ++latestRefresh.current;
    // A newer request still in flight must not starve a usable response.
    const isCurrent = () => !signal?.aborted && filterRequest === currentFilter.current && refresh >= appliedRefresh.current;
    return fetchTasks(filters)
      .then((page) => {
        if (!isCurrent()) return;
        appliedRefresh.current = refresh;
        setCounts(page.counts);
        setHiddenScheduled(page.hidden_scheduled ?? 0);
        if (older.current.key === requested && older.current.loaded) {
          setTasks((current) => withOlder(page.tasks, current));
        } else {
          older.current = { key: requested, loaded: false };
          setTasks(page.tasks);
          filterRequest.before = page.next_before;
          setNextBefore(page.next_before);
        }
        setError("");
      })
      .catch((e) => {
        if (isCurrent()) setError(e.message);
      })
      .finally(() => {
        if (isCurrent()) setLoadedFor(requested);
      });
  };

  useEffect(() => {
    setLoadedFor(null);
    setTasks([]);
    setCounts({});
    setHiddenScheduled(0);
    setNextBefore(null);
    setLoadingMore(false);
    setError("");
    older.current = { key: listKey, loaded: false };
  }, [listKey]);

  useEffect(() => {
    if (selectedTaskId) return;
    return startRealtimeTopic(["task.changed", "gate.changed"], async (signal) => { await load(signal); }, { fallbackPollMs: 3000 });
  }, [listKey, selectedTaskId]);

  const loadMore = () => {
    if (!nextBefore || loadingMore || loading) return;
    const requested = listKey;
    const filterRequest = currentFilter.current;
    if (filterRequest?.key !== requested) return;
    const isCurrent = () => filterRequest === currentFilter.current;
    const before = nextBefore;
    const canAppend = () => isCurrent() && before === filterRequest.before;
    setLoadingMore(true);
    fetchTasks({ ...filters, before })
      .then((page) => {
        if (!canAppend()) return;
        older.current = { key: requested, loaded: true };
        setTasks((current) => {
          const shown = new Set(current.map((t) => t.task_id));
          return [...current, ...page.tasks.filter((t) => !shown.has(t.task_id))];
        });
        filterRequest.before = page.next_before;
        setNextBefore(page.next_before);
        setCounts(page.counts);
        setHiddenScheduled(page.hidden_scheduled ?? 0);
        setError("");
      })
      .catch((e) => canAppend() && setError(e.message))
      .finally(() => { if (isCurrent()) setLoadingMore(false); });
  };

  const handleStop = async (taskId: string) => {
    if (!beginTaskAction(taskId)) return;
    setActionError("");
    try {
      await stopTask(taskId);
      load();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      endTaskAction(taskId);
    }
  };

  const handleStart = async (task: TaskInfo, startOver = false) => {
    if (!beginTaskAction(task.task_id)) return;
    setActionError("");
    try {
      // A ready task is started; a stopped, failed or cancelled one goes on from its saved plan, or is planned anew.
      await (task.status === READY_STATUS ? startReadyTask(task.task_id) : startTask(task.task_id, { startOver }));
      setConfirmStartOver(null);
      load();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      endTaskAction(task.task_id);
    }
  };

  useEffect(() => {
    if (!showArchived) return;
    const controller = new AbortController();
    setLoadingArchived(true);
    fetchArchivedTasksList(controller.signal)
      .then((list) => {
        if (controller.signal.aborted) return;
        setRemoteArchivedTasks(list);
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingArchived(false);
      });
    return () => controller.abort();
  }, [showArchived]);

  const handleArchive = async (task: TaskInfo) => {
    if (!beginTaskAction(task.task_id)) return;
    const signal = actionsAbort.current?.signal;
    if (!signal || signal.aborted) {
      endTaskAction(task.task_id);
      return;
    }
    setActionError("");
    try {
      await archiveTaskRequest(task.task_id, signal);
      if (signal.aborted) return;
      setConfirmDelete(null);
      setConfirmStartOver(null);
      setArchivedIds((prev) => {
        const next = new Set(prev);
        next.add(task.task_id);
        return next;
      });
      setLocalArchivedTasks((prev) => ({ ...prev, [task.task_id]: task }));
      setTasks((current) => current.filter((t) => t.task_id !== task.task_id));
    } catch (err) {
      if (signal.aborted) return;
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      if (!signal.aborted) endTaskAction(task.task_id);
    }
  };

  const handleUnarchive = async (task: TaskInfo) => {
    if (!beginTaskAction(task.task_id)) return;
    const signal = actionsAbort.current?.signal;
    if (!signal || signal.aborted) {
      endTaskAction(task.task_id);
      return;
    }
    setActionError("");
    try {
      await unarchiveTaskRequest(task.task_id, signal);
      if (signal.aborted) return;
      setArchivedIds((prev) => {
        const next = new Set(prev);
        next.delete(task.task_id);
        return next;
      });
      setLocalArchivedTasks((prev) => {
        const next = { ...prev };
        delete next[task.task_id];
        return next;
      });
      setRemoteArchivedTasks((prev) => prev.filter((t) => t.task_id !== task.task_id));
      setTasks((current) => (current.some((t) => t.task_id === task.task_id) ? current : [task, ...current]));
    } catch (err) {
      if (signal.aborted) return;
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      if (!signal.aborted) endTaskAction(task.task_id);
    }
  };

  const handleDelete = async (taskId: string) => {
    if (!beginTaskAction(taskId)) return;
    const signal = actionsAbort.current?.signal;
    if (!signal || signal.aborted) {
      endTaskAction(taskId);
      return;
    }
    setActionError("");
    try {
      const task = tasks.find((t) => t.task_id === taskId);
      const stoppedFirst = Boolean(task && isActiveTask(task));
      if (stoppedFirst) {
        await stopTask(taskId);
        if (signal.aborted) return;
      }
      try {
        await deleteTask(taskId);
      } catch (err) {
        if (signal.aborted) return;
        if (!stoppedFirst || !isTaskStillActiveError(err)) throw err;
        const settled = await waitForTaskInactive(taskId, signal);
        if (signal.aborted) return;
        if (!settled) {
          throw new Error(
            tx("任务仍在停止中，请稍后重试删除。", "Task is still stopping; try deleting again in a moment."),
          );
        }
        await deleteTask(taskId);
      }
      if (signal.aborted) return;
      setConfirmDelete(null);
      setTasks((current) => current.filter((t) => t.task_id !== taskId));
      load();
    } catch (err) {
      if (signal.aborted) return;
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      if (!signal.aborted) endTaskAction(taskId);
    }
  };

  const chosenProject = projects?.find((p) => p.project_id === newProject) ?? null;
  const isNewProject = newProject === NEW_PROJECT;
  const createAdvisorOn = !isNewProject && chosenProject?.advisor === "on";
  useEffect(() => {
    if (!showCreate || !createAdvisorOn) {
      setNewAdvisorProfile("");
      return;
    }
    let alive = true;
    fetchModelUses()
      .then((res) => {
        if (!alive) return;
        const adv = res.uses.find((u) => u.id === "advisor");
        setAdvisorCompatible(adv?.compatible_profiles ?? []);
      })
      .catch(() => {
        if (alive) setAdvisorCompatible([]);
      });
    return () => { alive = false; };
  }, [showCreate, createAdvisorOn]);
  const projectChosen = isNewProject ? !!newProjectName.trim() : !!chosenProject;
  /** The directory a task without its own work_dir would run in. */
  const defaultWorkDir = isNewProject ? newProjectDir.trim() : chosenProject?.work_dir || "";
  const allocateProjectDir = isNewProject && projectChosen && !!projectsRoot;
  const canCreate =
    !!newReq.trim() &&
    projectChosen &&
    (!!newWorkDir.trim() || !!defaultWorkDir || allocateProjectDir) &&
    !(isNewProject && backgroundTooLong(newProjectBackground));

  const resetCreate = () => {
    setShowCreate(false);
    setCreateError("");
    setNewReq("");
    setNewWorkDir("");
    setNewWorkspace({ mode: "", base: "" });
    setNewProjectName("");
    setNewProjectDir("");
    setNewProjectDesc("");
    setNewProjectBackground("");
    setNewProfiles({});
    setNewAdvisorProfile("");
    setNewWorkflow(null);
  };

  const openCreate = () => {
    setNewProject(selectedProject?.project_id ?? (projects?.length === 0 ? NEW_PROJECT : ""));
    setShowCreate(true);
  };

  const handleCreate = async () => {
    if (!canCreate) return;
    setCreating(true);
    setCreateError("");
    // An empty directory is left out so the project's default applies; so is a role without a chosen Agent Profile.
    const overrides = Object.fromEntries(Object.entries(newProfiles).filter(([role, profileId]) => profileId && !fixedProfiles[role as TaskRole]));
    const base = {
      requirement: newReq.trim(),
      workflow: workflows.rows.length ? workflowKey : undefined,
      work_dir: newWorkDir.trim() || undefined,
      profile_overrides: Object.keys(overrides).length ? overrides : undefined,
      advisor_profile_id: createAdvisorOn && newAdvisorProfile ? newAdvisorProfile : undefined,
      workspace_mode: newWorkspace.mode || undefined,
      base: newWorkspace.base.trim() || undefined,
      ...(newExecutionHost ? { execution_host: newExecutionHost } : {}),
    };
    try {
      const result = await createTask(
        isNewProject
          ? {
              ...base,
              project: {
                name: newProjectName.trim(),
                description: newProjectDesc.trim() || undefined,
                work_dir: newProjectDir.trim() || undefined,
                background: newProjectBackground.trim() ? newProjectBackground : undefined,
              },
            }
          : { ...base, project_id: newProject },
      );
      resetCreate();
      load();
      setSelectedTaskId(result.task_id);
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : String(err));
    } finally {
      setCreating(false);
    }
  };

  // The server filters by project and schedule too; this keeps the list right while a new filter loads.
  const projectTasks = tasks.filter(
    (t) =>
      !archivedIds.has(t.task_id) &&
      (!projectFilter || t.project_id === projectFilter) &&
      (!scheduleFilter || t.schedule_id === scheduleFilter) &&
      !(hideScheduled && t.schedule_id),
  );
  const archivedTasksMap = new Map<string, TaskInfo>();
  for (const item of remoteArchivedTasks) archivedTasksMap.set(item.task_id, item);
  for (const item of Object.values(localArchivedTasks)) archivedTasksMap.set(item.task_id, item);
  const archivedTasks = [...archivedTasksMap.values()].filter(
    (t) => !projectFilter || t.project_id === projectFilter,
  );
  const visibleTasks = showArchived ? archivedTasks : projectTasks;
  // The schedule filter's name: from its tasks, else asked once (an unknown schedule shows its id).
  const scheduleName = scheduleFilter
    ? projectTasks.find((t) => t.schedule_name)?.schedule_name || scheduleNames[scheduleFilter] || scheduleFilter
    : "";
  const nameKnown = !scheduleFilter || projectTasks.some((t) => t.schedule_name) || scheduleFilter in scheduleNames;
  useEffect(() => {
    if (nameKnown || loading) return;
    let alive = true;
    const asked = scheduleFilter;
    fetchSchedule(asked)
      .then((schedule) => alive && setScheduleNames((names) => ({ ...names, [asked]: schedule.name })))
      .catch(() => alive && setScheduleNames((names) => ({ ...names, [asked]: "" })));
    return () => {
      alive = false;
    };
  }, [nameKnown, loading, scheduleFilter]);
  // Every task under the URL's filters, not only the pages loaded.
  const total = Object.values(counts).reduce((sum, n) => sum + n, 0);
  const shownTotal = selected.length === 0 ? total : selected.reduce((sum, name) => sum + (counts[name] || 0), 0);

  if (selectedTaskId) {
    return (
      <TaskDetailRoute
        taskId={selectedTaskId}
        gateStep={gateStep}
        focusStep={focusStep}
        tab={tabParam}
        onTab={(tab) => {
          if (tab === "room" && tabParam === "room") return;
          onNavigate?.(`${taskPath}${tab === "overview" ? "" : `?tab=${tab}`}`);
        }}
        roomFilter={roomFilter}
        roomRole={roomRole}
        onRoomFilter={(filter, role) => {
          const next = new URLSearchParams({ tab: "room" });
          if (filter !== "all") next.set("filter", filter);
          if (role) next.set("role", role);
          onNavigate?.(`${taskPath}?${next}`);
        }}
        onBack={() => setSelectedTaskId(null)}
      />
    );
  }

  if (isBoardView && !selectedTaskId) {
    return (
      <div className="flex h-full flex-col">
        <div className="flex shrink-0 items-center justify-end border-b border-border/60 bg-card/50 px-4 py-1.5">
          <button
            type="button"
            onClick={() => {
              const next = new URLSearchParams(query || "");
              next.delete("view");
              onNavigate?.("", next.toString());
            }}
            className="text-xs text-muted-foreground hover:text-foreground"
          >
            {tx("切换传统列表", "Switch to Classic List")}
          </button>
        </div>
        <div className="min-h-0 flex-1">
          <TaskBoardPage
            projectId={projectFilter || undefined}
            onOpenTask={(id, opts) => {
              if (!id) return;
              const p = new URLSearchParams();
              if (opts?.pane) p.set("pane", opts.pane);
              if (opts?.inspector) p.set("inspector", opts.inspector);
              const suffix = p.toString();
              onNavigate?.(encodeURIComponent(id), suffix);
            }}
            onOpenWorkItem={(itemId) => {
              if (!itemId) return;
              window.location.hash = `#work-items?item=${encodeURIComponent(itemId)}`;
            }}
            onCreateTask={openCreate}
          />
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6 p-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold">{tx("任务", "Tasks")}</h1>
          <p className="text-sm text-muted-foreground mt-1">
            {isZh
              ? group ? `共 ${total} 个任务 · ${groupLabel(group, locale)}` : `共 ${total} 个任务`
              : group ? `${total} tasks · ${group.label}` : `${total} total tasks`}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            data-open-task-board=""
            onClick={() => {
              const next = new URLSearchParams(query || "");
              next.set("view", "board");
              onNavigate?.("", next.toString());
            }}
            className="flex items-center gap-2 rounded-lg border border-border px-3 py-2 text-sm text-muted-foreground hover:text-foreground transition-colors"
          >
            {tx("进度看板", "Board View")}
          </button>
          <button
            type="button"
            onClick={openCreate}
            className="flex items-center gap-2 rounded-lg bg-primary px-3 py-2 text-sm text-primary-foreground hover:bg-primary/90 transition-colors"
          >
            <Plus className="h-4 w-4" />
            {tx("新建任务", "New Task")}
          </button>
          <button
            type="button"
            onClick={() => void load()}
            className="flex items-center gap-2 rounded-lg border border-border px-3 py-2 text-sm text-muted-foreground hover:text-foreground transition-colors"
          >
            <RefreshCw className="h-4 w-4" />
            {tx("刷新", "Refresh")}
          </button>
        </div>
      </div>

      {/* List filters */}
      <div className="flex items-center gap-3 flex-wrap">
        <select
          aria-label={tx("项目", "Project")}
          value={projectFilter}
          onChange={(e) => setProjectFilter(e.target.value)}
          className="h-8 max-w-[14rem] rounded-md border border-input bg-transparent px-2 text-xs font-medium text-foreground pointer-coarse:h-11"
        >
          <option value="">{tx("全部项目", "All projects")}</option>
          {projects?.map((p) => (
            <option key={p.project_id} value={p.project_id}>{p.name}</option>
          ))}
          {projectFilter && !selectedProject && <option value={projectFilter}>{projectFilter}</option>}
        </select>
        {showManagerFilter && (
          <select
            aria-label={tx("Bot", "Bot")}
            value={managerFilter}
            onChange={(e) => setManagerFilter(e.target.value)}
            className="h-8 max-w-[14rem] rounded-md border border-input bg-transparent px-2 text-xs font-medium text-foreground pointer-coarse:h-11 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <option value="">{tx("全部 Bots", "All Bots")}</option>
            {managers?.map((manager) => (
              <option key={manager.id} value={manager.id}>
                {manager.builtin ? tx("秘书（默认）", "Secretary (default)") : manager.name}
                {!manager.enabled ? tx("（已禁用）", " (disabled)") : ""}
              </option>
            ))}
            {managerFilter && !selectedManager && (
              <option value={managerFilter}>
                {managerFilter}{managerMissing ? tx("（不可用）", " (unavailable)") : ""}
              </option>
            )}
          </select>
        )}
        {group && (
          <span className="inline-flex h-8 items-center gap-1 rounded-md bg-primary/10 pl-3 pr-1 text-xs font-medium text-primary ring-1 ring-inset ring-primary/20">
            {groupLabel(group, locale)}
            <button
              type="button"
              onClick={clearGroup}
              aria-label={
                isZh
                  ? `显示全部任务，不仅限${groupLabel(group, locale)}`
                  : `Show all tasks, not only ${group.label.toLowerCase()}`
              }
              className="flex h-6 w-6 items-center justify-center rounded-sm hover:bg-primary/20 pointer-coarse:min-h-11 pointer-coarse:min-w-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </span>
        )}
        {scheduleFilter && (
          <span className="inline-flex h-8 max-w-full items-center gap-1 rounded-md bg-primary/10 pl-3 pr-1 text-xs font-medium text-primary ring-1 ring-inset ring-primary/20">
            <span className="truncate">{isZh ? `定时任务：${scheduleName}` : `Schedule: ${scheduleName}`}</span>
            <button
              type="button"
              onClick={clearSchedule}
              aria-label={
                isZh
                  ? `显示全部任务，不仅限定时任务 ${scheduleName}`
                  : `Show all tasks, not only those of the schedule ${scheduleName}`
              }
              className="flex h-6 w-6 shrink-0 items-center justify-center rounded-sm hover:bg-primary/20 pointer-coarse:min-h-11 pointer-coarse:min-w-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </span>
        )}
        <label
          className={`inline-flex min-h-8 items-center gap-2 text-xs font-medium pointer-coarse:min-h-11 pointer-coarse:px-2 ${
            scheduleFilter ? "text-muted-foreground/60" : "cursor-pointer text-foreground"
          }`}
        >
          <input
            type="checkbox"
            className="h-4 w-4 accent-primary pointer-coarse:h-5 pointer-coarse:w-5"
            checked={hideScheduled}
            disabled={!!scheduleFilter}
            onChange={(e) => setHideScheduled(e.target.checked)}
          />
          {tx("隐藏定时任务", "Hide tasks from schedules")}
          {hideScheduled && hiddenScheduled > 0 && (
            <span className="font-normal text-muted-foreground">
              {isZh ? `已隐藏 ${hiddenScheduled} 个` : `${hiddenScheduled} hidden`}
            </span>
          )}
        </label>
        <div className="flex items-center gap-1 flex-wrap">
          {STATUS_FILTERS.map((f) => {
            const count = f === "all" ? total : counts[f] || 0;
            const pressed = !showArchived && (f === "all" ? selected.length === 0 : selected.includes(f));
            // Only a project with user gates has tasks that wait for the user.
            // An empty chip stays hidden unless this filter is the only selection; it can still be selected.
            if ((f === "waiting_user" || f === "awaiting_budget") && count === 0 && !(selected.length === 1 && selected[0] === f)) return null;
            return (
              <button
                key={f}
                type="button"
                aria-pressed={pressed}
                onClick={() => {
                  if (showArchived) setShowArchived(false);
                  if (f === "all") setStatuses([]);
                  else toggleStatus(f);
                }}
                className={`rounded-md px-3 py-1.5 text-xs font-medium transition-colors pointer-coarse:min-h-11 ${
                  pressed
                    ? "bg-primary text-primary-foreground"
                    : "bg-muted text-muted-foreground hover:text-foreground"
                }`}
              >
                {f === "all" ? tx("全部", "All") : filterLabel(f, locale)}
                {count > 0 && <span className="ml-1.5 opacity-70">{count}</span>}
              </button>
            );
          })}
          <button
            type="button"
            aria-pressed={showArchived}
            onClick={() => setShowArchived((prev) => !prev)}
            className={`inline-flex items-center gap-1 rounded-md px-3 py-1.5 text-xs font-medium transition-colors pointer-coarse:min-h-11 ${
              showArchived
                ? "bg-primary text-primary-foreground"
                : "bg-muted text-muted-foreground hover:text-foreground"
            }`}
          >
            <Archive className="h-3 w-3" aria-hidden="true" />
            {tx("已归档", "Archived")}
            {archivedTasks.length > 0 && <span className="ml-0.5 opacity-70">{archivedTasks.length}</span>}
          </button>
        </div>
      </div>

      {selectedProject ? (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-card px-5 py-3">
          <p className="flex min-w-0 items-center gap-2 text-sm">
            <Folder className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
            <span className="truncate font-medium">{selectedProject.name}</span>
            {selectedProject.work_dir && (
              <span className="hidden truncate font-mono text-xs text-muted-foreground sm:inline">
                {selectedProject.work_dir}
              </span>
            )}
          </p>
          <a
            href={`#projects/${selectedProject.project_id}`}
            className="inline-flex items-center gap-1 rounded-sm text-xs font-medium text-primary underline-offset-2 hover:underline pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            {tx("项目主页", "Project page")}
            <ArrowRight className="h-3 w-3" aria-hidden="true" />
          </a>
        </div>
      ) : (
        projectMissing &&
        confirmedMissing === projectFilter && (
          <div className="flex items-center justify-between gap-4 rounded-lg border border-border bg-card px-5 py-4 text-sm text-muted-foreground">
            <span>
              {isZh ? (
                <>项目 <span className="font-mono">{projectFilter}</span> 不存在。</>
              ) : (
                <>Project <span className="font-mono">{projectFilter}</span> does not exist.</>
              )}
            </span>
            <Button type="button" variant="outline" size="sm" onClick={() => setProjectFilter("")}>
              {tx("显示全部项目", "Show all projects")}
            </Button>
          </div>
        )
      )}

      {(managerMissing || (managerFilter && managerError)) && (
        <div role="status" className="flex flex-wrap items-center justify-between gap-4 rounded-lg border border-border bg-card px-5 py-4 text-sm text-muted-foreground">
          <span>
            {isZh
              ? `${managerMissing ? `Bot ${managerFilter} 不可用。` : `无法加载 Bots 列表：${managerError}`} Bot 筛选仍处于生效状态。`
              : `${managerMissing ? `Bot ${managerFilter} is unavailable.` : `Bots could not be loaded: ${managerError}`} The Bot filter is still applied.`}
          </span>
          <Button type="button" variant="outline" size="sm" onClick={() => setManagerFilter("")}>
            {tx("移除 Bot 筛选", "Remove Bot filter")}
          </Button>
        </div>
      )}

      {actionError && (
        <div role="alert" className="rounded-lg border border-destructive/50 bg-destructive/10 px-5 py-4 text-sm text-destructive">
          {actionError}
        </div>
      )}

      {error && !tasks.length && !showArchived && (
        <div className="rounded-lg border border-destructive/50 bg-destructive/10 px-5 py-4 text-sm text-destructive">
          {error}
        </div>
      )}

      {(showArchived ? loadingArchived && !visibleTasks.length : loading && !visibleTasks.length) ? (
        <div className="flex h-64 items-center justify-center">
          <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
        </div>
      ) : visibleTasks.length === 0 ? (
        <div className="flex h-64 items-center justify-center">
          <p className="text-sm text-muted-foreground">
            {showArchived
              ? tx("暂无已归档任务", "No archived tasks")
              : selected.length === 1
                ? isZh
                  ? `暂无「${filterLabel(selected[0], locale)}」状态的任务`
                  : `No ${filterLabel(selected[0], locale).toLowerCase()} tasks`
                : selected.length > 1 && total > 0
                  ? tx("没有符合所选状态的任务", "No tasks match the selected statuses")
                  : group
                    ? isZh ? `暂无任务 · ${groupLabel(group, locale)}` : `No tasks · ${group.label}`
                    : scheduleFilter
                      ? tx("该定时任务暂无生成的任务", "No tasks from this schedule")
                      : tx("暂无任务", "No tasks yet")}
          </p>
        </div>
      ) : (
        <div className="rounded-lg border border-border bg-card divide-y divide-border">
          {visibleTasks.map((task) => {
            const taskPending = pendingTaskIds.has(task.task_id);
            const agentsExpanded = Boolean(expandedAgentTaskIds[task.task_id]);
            const taskLabel = task.name || task.requirement || task.task_id;
            return (
            <div
              key={task.task_id}
              data-tasks-row={task.task_id}
              className="px-5 py-4 cursor-pointer hover:bg-muted/50 transition-colors"
              onClick={() => setSelectedTaskId(task.task_id)}
            >
              {/* A phone puts the actions under the title, so the title has the row's width and two lines. */}
              <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between sm:gap-4">
                <div className="flex items-start gap-3 min-w-0">
                  {statusIcon(task.status)}
                  <div className="min-w-0">
                    <p className="text-sm font-medium truncate max-sm:line-clamp-2 max-sm:whitespace-normal max-sm:break-words">{task.name || task.requirement}</p>
                    <div className="mt-1.5 flex items-center gap-2 flex-wrap">
                      {statusBadge(task.status, undefined, locale)}
                      <ScheduledBadge task={task} />
                      {!projectFilter && task.project_name && (
                        <span className="flex items-center gap-1 text-xs text-muted-foreground">
                          <Folder className="h-3 w-3" />
                          {task.project_name}
                        </span>
                      )}
                      <span className="text-xs text-muted-foreground">
                        {formatTime(task.created_at, locale)}
                      </span>
                      {task.completed_at && (
                        <span className="text-xs text-muted-foreground">
                          → {formatTime(task.completed_at, locale)}
                        </span>
                      )}
                      {durationLabel(task.created_at, task.completed_at, locale) && (
                        <span className="text-xs text-muted-foreground font-mono">
                          ({durationLabel(task.created_at, task.completed_at, locale)})
                        </span>
                      )}
                      {task.cost && task.cost.runs > 0 && (
                        <span
                          className="text-xs text-muted-foreground font-mono"
                          title={
                            isZh
                              ? `规划者、执行者与评审者在 ${task.cost.runs} 次运行中的总花费`
                              : `What its Planner, Workers and Reviewers spent over ${task.cost.runs} run${task.cost.runs === 1 ? "" : "s"}`
                          }
                        >
                          {formatUsd(task.cost.cost_usd)}
                        </span>
                      )}
                    </div>
                    {task.failed_checks && task.failed_checks.length > 0 && (
                      <FailedChecksLine taskId={task.task_id} checks={task.failed_checks} stepId={task.failed_check_step} />
                    )}
                  </div>
                </div>
                <div className="shrink-0 flex flex-wrap items-center gap-1 max-sm:pl-7">
                  {showArchived ? (
                    <button
                      type="button"
                      disabled={taskPending}
                      onClick={(e) => {
                        e.stopPropagation();
                        handleUnarchive(task);
                      }}
                      className="flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-primary hover:bg-primary/10 transition-colors disabled:opacity-50"
                    >
                      {taskPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <ArchiveRestore className="h-3.5 w-3.5" aria-hidden="true" />}
                      {tx("恢复", "Restore")}
                    </button>
                  ) : (
                    <>
                      <TaskAgentsToggleButton
                        taskId={task.task_id}
                        taskLabel={taskLabel}
                        expanded={agentsExpanded}
                        showLabel
                        onToggle={() =>
                          setExpandedAgentTaskIds((prev) => ({
                            ...prev,
                            [task.task_id]: !prev[task.task_id],
                          }))
                        }
                      />
                      <TaskChatEntry taskId={task.task_id} availability={chatAvailability} coordinatorMode={task.coordinator_mode} />
                      {isActiveTask(task) && (
                        <button
                          type="button"
                          disabled={taskPending}
                          onClick={(e) => {
                            e.stopPropagation();
                            handleStop(task.task_id);
                          }}
                          className="flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-warning hover:bg-warning/10 transition-colors disabled:opacity-50"
                        >
                          {taskPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <Pause className="h-3.5 w-3.5" />}
                          {tx("停止", "Stop")}
                        </button>
                      )}
                      {confirmStartOver === task.task_id ? (
                        <div className="flex items-center gap-1" onClick={(e) => e.stopPropagation()}>
                          <span className="text-xs text-muted-foreground">{tx("删除已有步骤？", "Delete its steps?")}</span>
                          <button
                            type="button"
                            disabled={taskPending}
                            onClick={() => handleStart(task, true)}
                            title={tx(
                              "删除该任务的步骤、计划和规划者会话，并根据需求重新规划",
                              "Delete the task's steps, plan and Planner session, then plan it anew from its requirement",
                            )}
                            className="inline-flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 bg-destructive text-destructive-foreground hover:bg-destructive/90 transition-colors disabled:opacity-50"
                          >
                            {taskPending && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
                            {tx("从头开始", "Start over")}
                          </button>
                          <button
                            type="button"
                            disabled={taskPending}
                            onClick={() => setConfirmStartOver(null)}
                            className="rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-muted-foreground hover:text-foreground transition-colors disabled:opacity-50"
                          >
                            {tx("取消", "No")}
                          </button>
                        </div>
                      ) : (
                        RESTARTABLE_STATUSES.includes(task.status) && (
                          <>
                            <button
                              type="button"
                              disabled={taskPending}
                              onClick={(e) => {
                                e.stopPropagation();
                                handleStart(task);
                              }}
                              title={
                                task.status === READY_STATUS
                                  ? undefined
                                  : tx("从已保存的计划继续执行：已验收的步骤会保留", "Continue from the saved plan: accepted steps are kept")
                              }
                              className="flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-success hover:bg-success/10 transition-colors disabled:opacity-50"
                            >
                              {taskPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <Play className="h-3.5 w-3.5" />}
                              {tx("开始", "Start")}
                            </button>
                            {task.status !== READY_STATUS && (
                              <button
                                type="button"
                                disabled={taskPending}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  setConfirmDelete(null);
                                  setConfirmStartOver(task.task_id);
                                }}
                                aria-label={tx("从头开始", "Start over")}
                                title={tx("从头开始：删除已有步骤并重新规划", "Start over: delete its steps and plan it anew")}
                                className="flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-muted-foreground hover:text-foreground hover:bg-muted transition-colors disabled:opacity-50"
                              >
                                <RotateCcw className="h-3.5 w-3.5" />
                                <span className="hidden sm:inline">{tx("从头开始", "Start over")}</span>
                              </button>
                            )}
                          </>
                        )
                      )}
                      {confirmStartOver !== task.task_id && confirmDelete !== task.task_id && ARCHIVABLE_TASK_STATUSES.has(task.status) && (
                        <button
                          type="button"
                          disabled={taskPending}
                          onClick={(e) => {
                            e.stopPropagation();
                            handleArchive(task);
                          }}
                          title={tx("归档任务", "Archive task")}
                          className="flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-muted-foreground hover:text-foreground hover:bg-muted transition-colors disabled:opacity-50"
                        >
                          {taskPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <Archive className="h-3.5 w-3.5" aria-hidden="true" />}
                          {tx("归档", "Archive")}
                        </button>
                      )}
                      {confirmStartOver === task.task_id ? null : confirmDelete === task.task_id ? (
                        <div className="flex items-center gap-1" onClick={(e) => e.stopPropagation()}>
                          <button
                            type="button"
                            disabled={taskPending}
                            onClick={() => handleDelete(task.task_id)}
                            className="inline-flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 bg-destructive text-destructive-foreground hover:bg-destructive/90 transition-colors disabled:opacity-50"
                          >
                            {taskPending && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
                            {tx("确认", "Confirm")}
                          </button>
                          <button
                            type="button"
                            disabled={taskPending}
                            onClick={() => setConfirmDelete(null)}
                            className="rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-muted-foreground hover:text-foreground transition-colors disabled:opacity-50"
                          >
                            {tx("取消", "No")}
                          </button>
                        </div>
                      ) : (
                        <button
                          type="button"
                          disabled={taskPending}
                          onClick={(e) => {
                            e.stopPropagation();
                            setConfirmStartOver(null);
                            setConfirmDelete(task.task_id);
                          }}
                          aria-label={tx("删除任务", "Delete task")}
                          className="flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-muted-foreground hover:text-destructive hover:bg-destructive/10 transition-colors disabled:opacity-50"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      )}
                    </>
                  )}
                </div>
              </div>
              {!showArchived && agentsExpanded && (
                <TaskAgentsTree
                  taskId={task.task_id}
                  expanded={agentsExpanded}
                  taskStatusHint={task.status}
                  coordinatorModeHint={task.coordinator_mode}
                  className="ml-7 mt-2.5 max-w-md"
                />
              )}
            </div>
            );
          })}
        </div>
      )}
      {!showArchived && !loading && projectTasks.length > 0 && (nextBefore || projectTasks.length < shownTotal) && (
        <div className="flex flex-wrap items-center justify-center gap-3 text-xs text-muted-foreground">
          <span>
            {isZh ? `已显示 ${projectTasks.length} / ${shownTotal}` : `Showing ${projectTasks.length} of ${shownTotal}`}
          </span>
          {nextBefore && (
            <Button type="button" variant="outline" size="sm" onClick={loadMore} disabled={loadingMore} className="h-11 sm:h-8">
              {loadingMore && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
              {tx("加载更多", "Load more")}
            </Button>
          )}
        </div>
      )}

      {/* Create task modal */}
      {showCreate && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
          <div className="w-full max-w-lg max-h-full overflow-y-auto rounded-xl border border-border bg-card p-6 shadow-xl">
            <h2 className="text-lg font-semibold mb-4">{tx("新建任务", "Create New Task")}</h2>
            <div className="space-y-4">
              <div>
                <label htmlFor="new-task-project" className="text-sm font-medium text-muted-foreground">
                  {tx("项目 *", "Project *")}
                </label>
                <select
                  id="new-task-project"
                  value={newProject}
                  onChange={(e) => { setNewProject(e.target.value); setNewWorkflow(null); }}
                  className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50"
                >
                  <option value="" disabled>{tx("请选择项目…", "Choose a project…")}</option>
                  {projects?.map((p) => (
                    <option key={p.project_id} value={p.project_id}>{p.name}</option>
                  ))}
                  <option value={NEW_PROJECT}>{tx("＋ 新建项目…", "＋ New project…")}</option>
                </select>
              </div>
              {isNewProject && (
                <div className="space-y-3 rounded-lg border border-border p-3">
                  <div className="grid gap-3 sm:grid-cols-2">
                    <div>
                      <label htmlFor="new-task-project-name" className="text-xs font-medium text-muted-foreground">
                        {tx("项目名称 *", "Project name *")}
                      </label>
                      <input
                        id="new-task-project-name"
                        type="text"
                        value={newProjectName}
                        maxLength={80}
                        onChange={(e) => setNewProjectName(e.target.value)}
                        placeholder="my-app"
                        className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50"
                      />
                    </div>
                    <div>
                      <label htmlFor="new-task-project-dir" className="text-xs font-medium text-muted-foreground">
                        {tx("默认目录", "Default directory")}
                      </label>
                      <input
                        id="new-task-project-dir"
                        type="text"
                        value={newProjectDir}
                        onChange={(e) => setNewProjectDir(e.target.value)}
                        placeholder="/path/to/project"
                        className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-primary/50"
                      />
                    </div>
                  </div>
                  <div>
                    <label htmlFor="new-task-project-desc" className="text-xs font-medium text-muted-foreground">
                      {tx("描述", "Description")}
                    </label>
                    <input
                      id="new-task-project-desc"
                      type="text"
                      value={newProjectDesc}
                      onChange={(e) => setNewProjectDesc(e.target.value)}
                      className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50"
                    />
                  </div>
                  <ProjectBackgroundField
                    id="new-task-project-background"
                    value={newProjectBackground}
                    onChange={setNewProjectBackground}
                    rows={4}
                  />
                </div>
              )}
              <div>
                <label className="text-sm font-medium text-muted-foreground">{tx("任务需求 *", "Requirement *")}</label>
                <textarea
                  value={newReq}
                  onChange={(e) => setNewReq(e.target.value)}
                  placeholder={tx("描述这个任务需要完成什么…", "Describe what this task should accomplish...")}
                  rows={3}
                  className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50 resize-none"
                />
              </div>
              <div>
                <label className="text-sm font-medium text-muted-foreground">
                  {tx("工作目录", "Work Directory")}{defaultWorkDir || allocateProjectDir ? "" : " *"}
                </label>
                <input
                  type="text"
                  value={newWorkDir}
                  onChange={(e) => setNewWorkDir(e.target.value)}
                  placeholder={defaultWorkDir
                    ? isZh ? `默认：${defaultWorkDir}` : `Default: ${defaultWorkDir}`
                    : allocateProjectDir
                      ? isZh ? `默认：在 ${projectsRoot} 下自动创建新目录` : `Default: a new directory under ${projectsRoot}`
                      : "~/projects/my-app"}
                  className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-primary/50"
                />
                <p className="mt-1 text-xs text-muted-foreground">
                  {isZh ? (
                    <>
                      {defaultWorkDir
                        ? "留空则使用项目的默认目录。"
                        : allocateProjectDir
                          ? `留空时，Looper 会在 ${projectsRoot} 下自动创建新项目目录。`
                          : projectChosen
                            ? `必填：${isNewProject ? "该新项目" : "该项目"}尚未设置默认目录。`
                            : ""}
                      任务执行的工作目录：支持绝对路径或 ~/ 开头路径，若不存在会自动创建。
                    </>
                  ) : (
                    <>
                      {defaultWorkDir
                        ? "Leave empty to use the project's default directory. "
                        : allocateProjectDir
                          ? `Leave empty: Looper creates the new project's directory under ${projectsRoot}. `
                          : projectChosen
                            ? `Required: ${isNewProject ? "the new project" : "this project"} has no default directory. `
                            : ""}
                      The directory the task works on: an absolute path or one starting with ~/. Created if it does not
                      exist.
                    </>
                  )}
                </p>
              </div>
              <TaskWorkspaceField
                dir={newWorkDir.trim() || (isNewProject ? newProjectDir.trim() : "")}
                projectId={isNewProject ? null : newProject || null}
                value={newWorkspace}
                onChange={setNewWorkspace}
              />
              <RemoteHostPicker
                value={newExecutionHost}
                onChange={setNewExecutionHost}
                lazy
              />
              {workflows.rows.length > 0 && (
                <details
                  data-legacy-workflow-disclosure=""
                  open={workflowKey !== "none"}
                  className="rounded-md border border-border/70 bg-muted/20 px-3 py-2"
                >
                  <summary className="cursor-pointer text-xs font-medium text-muted-foreground hover:text-foreground">
                    {tx("历史工作流配置（已下线，默认使用 Bot 协调与动态 Worker 模式）", "Legacy workflow preset (deprecated; Bot Coordinator mode is default)")}
                  </summary>
                  <div className="mt-2">
                    <WorkflowField rows={workflows.rows} value={workflowKey} onChange={setNewWorkflow}
                      preview={{ projectId: isNewProject ? null : newProject || null, profiles: newProfiles }} />
                  </div>
                </details>
              )}
              {workflows.error && <p role="alert" className="text-xs text-destructive">{workflows.error}</p>}
              <TaskProfilesField
                value={newProfiles}
                onChange={setNewProfiles}
                fixed={fixedProfiles}
                advisorOn={createAdvisorOn}
                advisorProfile={newAdvisorProfile}
                onAdvisorChange={setNewAdvisorProfile}
                advisorProfiles={advisorCompatible}
              />
              <p className="text-xs text-muted-foreground">
                {isZh ? (
                  <>任务创建后将处于<strong>就绪（未启动）</strong>状态：你可以先检查和调整配置，再点击「开始」。</>
                ) : (
                  <>The task is created <strong>ready, not started</strong>: review and edit its configuration, then press Start.</>
                )}
              </p>
              {createError && <p className="text-xs text-destructive">{createError}</p>}
              <div className="flex justify-end gap-2">
                <button
                  type="button"
                  onClick={resetCreate}
                  className="rounded-lg border border-border px-4 py-2 text-sm text-muted-foreground hover:text-foreground transition-colors"
                >
                  {tx("取消", "Cancel")}
                </button>
                <button
                  type="button"
                  onClick={handleCreate}
                  disabled={!canCreate || creating}
                  className="flex items-center gap-2 rounded-lg bg-primary px-4 py-2 text-sm text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50"
                >
                  {creating && <Loader2 className="h-4 w-4 animate-spin" />}
                  {tx("创建", "Create")}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
