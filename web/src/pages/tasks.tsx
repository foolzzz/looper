import { startPolling } from "@/lib/polling";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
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
import { V1Error } from "@/lib/v1";
import { useProjects } from "@/lib/use-projects";
import { fetchModelUses, type ModelUseCompatibleProfile } from "@/lib/api-model-uses";
import { AgentProfileSelect } from "@/components/agent-profiles";
import { ScheduledBadge } from "@/components/scheduled-badge";
import { AGENT_PROFILE } from "@/lib/settings-pages";
import { formatUsd } from "@/lib/usage";
import { ProjectBackgroundField, backgroundTooLong } from "@/components/project-background-field";
import { TaskWorkspaceField, type WorkspaceChoice } from "@/components/task-workspace-field";
import { WorkflowField, useWorkflows } from "@/components/workflows";
import { TaskDetailRoute } from "./task-detail";

// Chip order only; the backend defines the statuses each filter covers and counts them.
const STATUS_FILTERS = [
  "all", "init", "running", "waiting", "waiting_user", "awaiting_budget", "pending", "completed", "failed", "cancelled", "stopped",
] as const;
type StatusFilter = (typeof STATUS_FILTERS)[number];
type StatusChip = Exclude<StatusFilter, "all">;

/** Shown when the address has neither `status` nor `group` nor `schedule`. Change this to change the page's default view. */
export const DEFAULT_STATUS_FILTERS = ["init", "running", "waiting", "waiting_user", "awaiting_budget", "pending"] as const satisfies readonly StatusChip[];

const STATUS_CHIPS: readonly StatusChip[] = STATUS_FILTERS.filter((name): name is StatusChip => name !== "all");

function statusBadge(status: string, label?: string) {
  switch (status) {
    case "waiting":
      return <Badge variant="outline">{label ?? "Waiting"}</Badge>;
    case "running":
      return <Badge variant="default">{label ?? "Running"}</Badge>;
    case "pending":
      return <Badge variant="warning">{label ?? "Pending"}</Badge>;
    case "completed":
      return <Badge variant="success">{label ?? "Completed"}</Badge>;
    case "failed":
      return <Badge variant="destructive">{label ?? "Failed"}</Badge>;
    case "cancelled":
      return <Badge variant="outline">{label ?? "Cancelled"}</Badge>;
    case "stopped":
      return <Badge variant="warning">{label ?? "Stopped"}</Badge>;
    case READY_STATUS:
      return <Badge variant="outline">{label ?? READY_LABEL}</Badge>;
    case "executing":
      return <Badge variant="default">{label ?? "Executing"}</Badge>;
    case "awaiting_budget":
      return <Badge variant="warning">{label ?? "等你决定花费"}</Badge>;
    case "waiting_user":
      return <Badge variant="warning">{label ?? "Waiting for you"}</Badge>;
    case "handing_back":
      return <Badge variant="outline">{label ?? "Handing back"}</Badge>;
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
  return (
    <span className="inline-flex items-center gap-1.5">
      {statusIcon(status)}
      {statusBadge(status, label)}
    </span>
  );
}

const RESTARTABLE_STATUSES = ["stopped", "failed", "cancelled", READY_STATUS];

/** A status filter's name. */
function filterLabel(filter: string): string {
  if (filter === READY_STATUS) return "Ready";
  if (filter === "awaiting_budget") return "等你决定花费";
  if (filter === "waiting_user") return "Waiting for you";
  return filter.charAt(0).toUpperCase() + filter.slice(1);
}

function formatTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "—";
  return d.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function durationLabel(created: string | null | undefined, completed: string | null | undefined): string | null {
  if (!created || !completed) return null;
  const ms = new Date(completed).getTime() - new Date(created).getTime();
  if (isNaN(ms) || ms < 0) return null;
  if (ms < 1000) return `${ms}ms`;
  const sec = Math.round(ms / 1000);
  if (sec < 60) return `${sec}s`;
  const min = Math.floor(sec / 60);
  const rem = sec % 60;
  return rem > 0 ? `${min}m ${rem}s` : `${min}m`;
}

/** The create form's project choice that reveals the new-project fields. */
const NEW_PROJECT = "__new__";

const TASK_ROLES: { id: TaskRole; label: string }[] = [
  { id: "planner", label: "Planner" },
  { id: "worker", label: "Worker" },
  { id: "reviewer", label: "Reviewer" },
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
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-medium text-muted-foreground">{AGENT_PROFILE.plural}</legend>
      <div className="grid grid-cols-[auto_minmax(0,1fr)] items-start gap-x-3 gap-y-2">
        {TASK_ROLES.map((role) => (
          <div key={role.id} className="contents">
            <label htmlFor={`new-task-profile-${role.id}`} className="pt-2 text-xs text-muted-foreground">{role.label}</label>
            <AgentProfileSelect
              id={`new-task-profile-${role.id}`}
              value={fixed[role.id] ?? value[role.id] ?? ""}
              disabled={!!fixed[role.id]}
              onChange={(profile) => onChange({ ...value, [role.id]: profile })}
              emptyLabel="From settings"
              roles={[role.id]}
              className="w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50"
            />
          </div>
        ))}
        {advisorOn && (
          <div className="contents" data-create-advisor-row="true">
            <label htmlFor="new-task-profile-advisor" className="pt-2 text-xs text-muted-foreground">
              Advisor · 顾问
            </label>
            <select
              id="new-task-profile-advisor"
              value={advisorProfile}
              onChange={(e) => onAdvisorChange?.(e.target.value)}
              className="w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50"
            >
              <option value="">Wait for Planner initialization / 等待规划者初始化</option>
              {advisorProfiles.map((item) => (
                <option key={item.profile_id} value={item.profile_id} disabled={!item.compatible}>
                  {item.compatible || item.reasons.length === 0
                    ? item.name
                    : `${item.name} (incompatible: ${item.reasons.join(", ")})`}
                </option>
              ))}
            </select>
          </div>
        )}
      </div>
      <p className="text-xs text-muted-foreground">
        Optional. A chosen {AGENT_PROFILE.name} runs that role for this task only, over the project&apos;s{" "}
        {AGENT_PROFILE.plural} and Settings → Roles.
        {advisorOn && " Leave Advisor empty to let the Planner initialize it from compatible profiles."}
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
  const params = new URLSearchParams(query || "");
  const projectFilter = params.get("project") || "";
  const groupParam = params.get("group");
  const groupFilter = isTaskGroup(groupParam) ? groupParam : null;
  const group = TASK_GROUPS.find((g) => g.id === groupFilter) ?? null;
  const scheduleFilter = params.get("schedule") || "";
  const managerFilter = params.get("manager") || "";
  const searchFilter = params.get("query") || "";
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
  const taskParams = new URLSearchParams(taskQuery);
  const gateStep = taskParams.get("gate");
  const tabParam = taskParams.get("tab");
  const focusStep = taskParams.get("step");
  const roomFilter = new URLSearchParams(taskQuery).get("filter");
  const roomRole = new URLSearchParams(taskQuery).get("role");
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
    return startPolling(async (signal) => { await load(signal); }, 3000);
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
        if (!settled) throw new Error("Task is still stopping; try deleting again in a moment.");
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
      (!projectFilter || t.project_id === projectFilter) &&
      (!scheduleFilter || t.schedule_id === scheduleFilter) &&
      !(hideScheduled && t.schedule_id),
  );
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

  return (
    <div className="space-y-6 p-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold">Tasks</h1>
          <p className="text-sm text-muted-foreground mt-1">
            {group ? `${total} tasks · ${group.label}` : `${total} total tasks`}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={openCreate}
            className="flex items-center gap-2 rounded-lg bg-primary px-3 py-2 text-sm text-primary-foreground hover:bg-primary/90 transition-colors"
          >
            <Plus className="h-4 w-4" />
            New Task
          </button>
          <button
            type="button"
            onClick={() => void load()}
            className="flex items-center gap-2 rounded-lg border border-border px-3 py-2 text-sm text-muted-foreground hover:text-foreground transition-colors"
          >
            <RefreshCw className="h-4 w-4" />
            Refresh
          </button>
        </div>
      </div>

      {/* List filters */}
      <div className="flex items-center gap-3 flex-wrap">
        <select
          aria-label="Project"
          value={projectFilter}
          onChange={(e) => setProjectFilter(e.target.value)}
          className="h-8 max-w-[14rem] rounded-md border border-input bg-transparent px-2 text-xs font-medium text-foreground pointer-coarse:h-11"
        >
          <option value="">All projects</option>
          {projects?.map((p) => (
            <option key={p.project_id} value={p.project_id}>{p.name}</option>
          ))}
          {projectFilter && !selectedProject && <option value={projectFilter}>{projectFilter}</option>}
        </select>
        {showManagerFilter && (
          <select
            aria-label="Manager"
            value={managerFilter}
            onChange={(e) => setManagerFilter(e.target.value)}
            className="h-8 max-w-[14rem] rounded-md border border-input bg-transparent px-2 text-xs font-medium text-foreground pointer-coarse:h-11 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <option value="">All Managers</option>
            {managers?.map((manager) => (
              <option key={manager.id} value={manager.id}>
                {manager.builtin ? "Default Manager" : manager.name}{!manager.enabled ? " (disabled)" : ""}
              </option>
            ))}
            {managerFilter && !selectedManager && (
              <option value={managerFilter}>
                {managerFilter}{managerMissing ? " (unavailable)" : ""}
              </option>
            )}
          </select>
        )}
        {group && (
          <span className="inline-flex h-8 items-center gap-1 rounded-md bg-primary/10 pl-3 pr-1 text-xs font-medium text-primary ring-1 ring-inset ring-primary/20">
            {group.label}
            <button
              type="button"
              onClick={clearGroup}
              aria-label={`Show all tasks, not only ${group.label.toLowerCase()}`}
              className="flex h-6 w-6 items-center justify-center rounded-sm hover:bg-primary/20 pointer-coarse:min-h-11 pointer-coarse:min-w-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </span>
        )}
        {scheduleFilter && (
          <span className="inline-flex h-8 max-w-full items-center gap-1 rounded-md bg-primary/10 pl-3 pr-1 text-xs font-medium text-primary ring-1 ring-inset ring-primary/20">
            <span className="truncate">Schedule: {scheduleName}</span>
            <button
              type="button"
              onClick={clearSchedule}
              aria-label={`Show all tasks, not only those of the schedule ${scheduleName}`}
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
          Hide tasks from schedules
          {hideScheduled && hiddenScheduled > 0 && (
            <span className="font-normal text-muted-foreground">{hiddenScheduled} hidden</span>
          )}
        </label>
        <div className="flex items-center gap-1 flex-wrap">
          {STATUS_FILTERS.map((f) => {
            const count = f === "all" ? total : counts[f] || 0;
            const pressed = f === "all" ? selected.length === 0 : selected.includes(f);
            // Only a project with user gates has tasks that wait for the user.
            // An empty chip stays hidden unless this filter is the only selection; it can still be selected.
            if ((f === "waiting_user" || f === "awaiting_budget") && count === 0 && !(selected.length === 1 && selected[0] === f)) return null;
            return (
              <button
                key={f}
                type="button"
                aria-pressed={pressed}
                onClick={() => (f === "all" ? setStatuses([]) : toggleStatus(f))}
                className={`rounded-md px-3 py-1.5 text-xs font-medium transition-colors pointer-coarse:min-h-11 ${
                  pressed
                    ? "bg-primary text-primary-foreground"
                    : "bg-muted text-muted-foreground hover:text-foreground"
                }`}
              >
                {f === "all" ? "All" : filterLabel(f)}
                {count > 0 && <span className="ml-1.5 opacity-70">{count}</span>}
              </button>
            );
          })}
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
            Project page
            <ArrowRight className="h-3 w-3" aria-hidden="true" />
          </a>
        </div>
      ) : (
        projectMissing &&
        confirmedMissing === projectFilter && (
          <div className="flex items-center justify-between gap-4 rounded-lg border border-border bg-card px-5 py-4 text-sm text-muted-foreground">
            <span>
              Project <span className="font-mono">{projectFilter}</span> does not exist.
            </span>
            <Button type="button" variant="outline" size="sm" onClick={() => setProjectFilter("")}>
              Show all projects
            </Button>
          </div>
        )
      )}

      {(managerMissing || (managerFilter && managerError)) && (
        <div role="status" className="flex flex-wrap items-center justify-between gap-4 rounded-lg border border-border bg-card px-5 py-4 text-sm text-muted-foreground">
          <span>
            {managerMissing ? `Manager ${managerFilter} is unavailable.` : `Managers could not be loaded: ${managerError}`}
            {" "}The Manager filter is still applied.
          </span>
          <Button type="button" variant="outline" size="sm" onClick={() => setManagerFilter("")}>
            Remove Manager filter
          </Button>
        </div>
      )}

      {actionError && (
        <div role="alert" className="rounded-lg border border-destructive/50 bg-destructive/10 px-5 py-4 text-sm text-destructive">
          {actionError}
        </div>
      )}

      {error && !tasks.length && (
        <div className="rounded-lg border border-destructive/50 bg-destructive/10 px-5 py-4 text-sm text-destructive">
          {error}
        </div>
      )}

      {loading && !projectTasks.length ? (
        <div className="flex h-64 items-center justify-center">
          <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
        </div>
      ) : projectTasks.length === 0 ? (
        <div className="flex h-64 items-center justify-center">
          <p className="text-sm text-muted-foreground">
            {selected.length === 1
              ? `No ${filterLabel(selected[0]).toLowerCase()} tasks`
              : selected.length > 1 && total > 0
                ? "No tasks match the selected statuses"
                : group
                ? `No tasks · ${group.label}`
                : scheduleFilter
                  ? "No tasks from this schedule"
                  : "No tasks yet"}
          </p>
        </div>
      ) : (
        <div className="rounded-lg border border-border bg-card divide-y divide-border">
          {projectTasks.map((task) => {
            const taskPending = pendingTaskIds.has(task.task_id);
            return (
            <div
              key={task.task_id}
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
                      {statusBadge(task.status)}
                      <ScheduledBadge task={task} />
                      {!projectFilter && task.project_name && (
                        <span className="flex items-center gap-1 text-xs text-muted-foreground">
                          <Folder className="h-3 w-3" />
                          {task.project_name}
                        </span>
                      )}
                      <span className="text-xs text-muted-foreground">
                        {formatTime(task.created_at)}
                      </span>
                      {task.completed_at && (
                        <span className="text-xs text-muted-foreground">
                          → {formatTime(task.completed_at)}
                        </span>
                      )}
                      {durationLabel(task.created_at, task.completed_at) && (
                        <span className="text-xs text-muted-foreground font-mono">
                          ({durationLabel(task.created_at, task.completed_at)})
                        </span>
                      )}
                      {task.cost && task.cost.runs > 0 && (
                        <span
                          className="text-xs text-muted-foreground font-mono"
                          title={`What its Planner, Workers and Reviewers spent over ${task.cost.runs} run${task.cost.runs === 1 ? "" : "s"}`}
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
                  <TaskChatEntry taskId={task.task_id} availability={chatAvailability} />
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
                      Stop
                    </button>
                  )}
                  {confirmStartOver === task.task_id ? (
                    <div className="flex items-center gap-1" onClick={(e) => e.stopPropagation()}>
                      <span className="text-xs text-muted-foreground">Delete its steps?</span>
                      <button
                        type="button"
                        disabled={taskPending}
                        onClick={() => handleStart(task, true)}
                        title="Delete the task's steps, plan and Planner session, then plan it anew from its requirement"
                        className="inline-flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 bg-destructive text-destructive-foreground hover:bg-destructive/90 transition-colors disabled:opacity-50"
                      >
                        {taskPending && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
                        Start over
                      </button>
                      <button
                        type="button"
                        disabled={taskPending}
                        onClick={() => setConfirmStartOver(null)}
                        className="rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-muted-foreground hover:text-foreground transition-colors disabled:opacity-50"
                      >
                        No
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
                          title={task.status === READY_STATUS ? undefined : "Continue from the saved plan: accepted steps are kept"}
                          className="flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-success hover:bg-success/10 transition-colors disabled:opacity-50"
                        >
                          {taskPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <Play className="h-3.5 w-3.5" />}
                          Start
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
                            aria-label="Start over"
                            title="Start over: delete its steps and plan it anew"
                            className="flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-muted-foreground hover:text-foreground hover:bg-muted transition-colors disabled:opacity-50"
                          >
                            <RotateCcw className="h-3.5 w-3.5" />
                            <span className="hidden sm:inline">Start over</span>
                          </button>
                        )}
                      </>
                    )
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
                        Confirm
                      </button>
                      <button
                        type="button"
                        disabled={taskPending}
                        onClick={() => setConfirmDelete(null)}
                        className="rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-muted-foreground hover:text-foreground transition-colors disabled:opacity-50"
                      >
                        No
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
                      aria-label="Delete task"
                      className="flex items-center justify-center gap-1 rounded-md px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:min-w-11 text-muted-foreground hover:text-destructive hover:bg-destructive/10 transition-colors disabled:opacity-50"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              </div>
            </div>
            );
          })}
        </div>
      )}
      {!loading && projectTasks.length > 0 && (nextBefore || projectTasks.length < shownTotal) && (
        <div className="flex flex-wrap items-center justify-center gap-3 text-xs text-muted-foreground">
          <span>
            Showing {projectTasks.length} of {shownTotal}
          </span>
          {nextBefore && (
            <Button type="button" variant="outline" size="sm" onClick={loadMore} disabled={loadingMore} className="h-11 sm:h-8">
              {loadingMore && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
              Load more
            </Button>
          )}
        </div>
      )}

      {/* Create task modal */}
      {showCreate && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
          <div className="w-full max-w-lg max-h-full overflow-y-auto rounded-xl border border-border bg-card p-6 shadow-xl">
            <h2 className="text-lg font-semibold mb-4">Create New Task</h2>
            <div className="space-y-4">
              <div>
                <label htmlFor="new-task-project" className="text-sm font-medium text-muted-foreground">Project *</label>
                <select
                  id="new-task-project"
                  value={newProject}
                  onChange={(e) => { setNewProject(e.target.value); setNewWorkflow(null); }}
                  className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50"
                >
                  <option value="" disabled>Choose a project…</option>
                  {projects?.map((p) => (
                    <option key={p.project_id} value={p.project_id}>{p.name}</option>
                  ))}
                  <option value={NEW_PROJECT}>＋ New project…</option>
                </select>
              </div>
              {isNewProject && (
                <div className="space-y-3 rounded-lg border border-border p-3">
                  <div className="grid gap-3 sm:grid-cols-2">
                    <div>
                      <label htmlFor="new-task-project-name" className="text-xs font-medium text-muted-foreground">Project name *</label>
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
                      <label htmlFor="new-task-project-dir" className="text-xs font-medium text-muted-foreground">Default directory</label>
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
                    <label htmlFor="new-task-project-desc" className="text-xs font-medium text-muted-foreground">Description</label>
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
                <label className="text-sm font-medium text-muted-foreground">Requirement *</label>
                <textarea
                  value={newReq}
                  onChange={(e) => setNewReq(e.target.value)}
                  placeholder="Describe what this task should accomplish..."
                  rows={3}
                  className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50 resize-none"
                />
              </div>
              <div>
                <label className="text-sm font-medium text-muted-foreground">
                  Work Directory{defaultWorkDir || allocateProjectDir ? "" : " *"}
                </label>
                <input
                  type="text"
                  value={newWorkDir}
                  onChange={(e) => setNewWorkDir(e.target.value)}
                  placeholder={defaultWorkDir
                    ? `Default: ${defaultWorkDir}`
                    : allocateProjectDir
                      ? `Default: a new directory under ${projectsRoot}`
                      : "~/projects/my-app"}
                  className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-primary/50"
                />
                <p className="mt-1 text-xs text-muted-foreground">
                  {defaultWorkDir
                    ? "Leave empty to use the project's default directory. "
                    : allocateProjectDir
                      ? `Leave empty: Looper creates the new project's directory under ${projectsRoot}. `
                      : projectChosen
                        ? `Required: ${isNewProject ? "the new project" : "this project"} has no default directory. `
                        : ""}
                  The directory the task works on: an absolute path or one starting with ~/. Created if it does not
                  exist.
                </p>
              </div>
              <TaskWorkspaceField
                dir={newWorkDir.trim() || (isNewProject ? newProjectDir.trim() : "")}
                projectId={isNewProject ? null : newProject || null}
                value={newWorkspace}
                onChange={setNewWorkspace}
              />
              <WorkflowField rows={workflows.rows} value={workflowKey} onChange={setNewWorkflow}
                preview={{ projectId: isNewProject ? null : newProject || null, profiles: newProfiles }} />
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
                The task is created <strong>ready, not started</strong>: review and edit its configuration, then press Start.
              </p>
              {createError && <p className="text-xs text-destructive">{createError}</p>}
              <div className="flex justify-end gap-2">
                <button
                  type="button"
                  onClick={resetCreate}
                  className="rounded-lg border border-border px-4 py-2 text-sm text-muted-foreground hover:text-foreground transition-colors"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={handleCreate}
                  disabled={!canCreate || creating}
                  className="flex items-center gap-2 rounded-lg bg-primary px-4 py-2 text-sm text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50"
                >
                  {creating && <Loader2 className="h-4 w-4 animate-spin" />}
                  Create
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
