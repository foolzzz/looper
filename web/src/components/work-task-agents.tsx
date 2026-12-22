import { useCallback, useEffect, useMemo, useRef, useState, type MouseEvent } from "react";
import { Bot, ChevronDown, ChevronRight, Cpu, Loader2, ShieldCheck, X } from "lucide-react";
import { formatEmployeeDisplayName } from "@/components/digital-employee-roster-pane";
import { taskAgentShortLabel } from "@/components/work-agent-transcript";
import { isPlainClick } from "@/components/work-row";
import { buildWorkerHierarchy, WorkSessionTree } from "@/components/work-session-tree";
import {
  fetchChatTargets,
  fetchTaskDetail,
  type ChatTargetInfo,
  type TaskDetail,
} from "@/lib/api";
import { listLiveWorkers, type LiveWorkerSummary } from "@/lib/api-live-workers";
import { useWorkLocale } from "@/lib/i18n";
import { realtimeHub, type LiveWorkerDeltaEvent, type LiveWorkerStateEvent } from "@/lib/realtime-hub";
import { errorText } from "@/lib/use-action";
import { useProjects } from "@/lib/use-projects";
import { cn } from "@/lib/utils";
import { isUnstartedTask, workTaskSub } from "@/lib/work";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const CHAT_TARGETS_TTL_MS = 5_000;

export type TaskAgentLinkTarget =
  | { kind: "coordinator" }
  | { kind: "live_worker"; dispatchId: string }
  | { kind: "step_agent"; agentId: string };

/** Build a `#work/task/...` hash URL targeting the task's coordinator, a Live Worker seat, or a step agent. */
export function workTaskAgentHref(taskId: string, target?: TaskAgentLinkTarget): string {
  if (!target || target.kind === "coordinator") {
    return `#work/${workTaskSub(taskId)}`;
  }
  if (target.kind === "live_worker") {
    return `#work/${workTaskSub(taskId, `live-${target.dispatchId}`)}`;
  }
  return `#work/${workTaskSub(taskId, target.agentId)}`;
}

export function filterTaskStepAgents(
  targets: ChatTargetInfo[],
  isEmployeeMode: boolean,
  hasHistoricalSteps: boolean,
): ChatTargetInfo[] {
  if (isEmployeeMode && !hasHistoricalSteps) return [];
  return targets.filter(
    (t) =>
      (t.kind === "worker" || t.kind === "reviewer")
      && !t.id.startsWith("live-"),
  );
}

export interface ActiveTaskAgentsSnapshot {
  taskId: string;
  projectId?: string | null;
  status: string;
  isEmployeeMode: boolean;
  coordinatorLabel: string;
  liveWorkers: LiveWorkerSummary[];
  stepAgents: ChatTargetInfo[];
}

interface TaskAgentsRosterState {
  loading: boolean;
  loaded: boolean;
  error: string | null;
  workersError: string | null;
  projectId: string | null;
  status: string;
  isEmployeeMode: boolean;
  managerId: string;
  managerName: string;
  liveWorkers: LiveWorkerSummary[];
  stepAgents: ChatTargetInfo[];
}

const taskRosterCache = new Map<string, TaskAgentsRosterState>();
let chatTargetsCache: { at: number; targets: ChatTargetInfo[] } | null = null;
let chatTargetsInFlight: Promise<ChatTargetInfo[]> | null = null;

/** Clear shared in-memory caches (intended for unit tests). */
export function clearTaskAgentsCache(): void {
  taskRosterCache.clear();
  chatTargetsCache = null;
  chatTargetsInFlight = null;
}

async function fetchCachedChatTargets(signal?: AbortSignal): Promise<ChatTargetInfo[]> {
  const now = Date.now();
  if (chatTargetsCache && now - chatTargetsCache.at < CHAT_TARGETS_TTL_MS) {
    return chatTargetsCache.targets;
  }
  if (!chatTargetsInFlight) {
    chatTargetsInFlight = fetchChatTargets(signal)
      .then((targets) => {
        chatTargetsCache = { at: Date.now(), targets };
        return targets;
      })
      .finally(() => {
        chatTargetsInFlight = null;
      });
  }
  return chatTargetsInFlight;
}

function emptyState(statusHint = "", coordinatorModeHint?: string | null): TaskAgentsRosterState {
  return {
    loading: false,
    loaded: false,
    error: null,
    workersError: null,
    projectId: null,
    status: statusHint,
    isEmployeeMode: coordinatorModeHint === "employee",
    managerId: "manager",
    managerName: "",
    liveWorkers: [],
    stepAgents: [],
  };
}

function useTaskAgentsRoster({
  taskId,
  expanded,
  taskStatusHint = "",
  coordinatorModeHint = null,
  activeSnapshot = null,
}: {
  taskId: string;
  expanded: boolean;
  taskStatusHint?: string;
  coordinatorModeHint?: string | null;
  activeSnapshot?: ActiveTaskAgentsSnapshot | null;
}) {
  const [state, setState] = useState<TaskAgentsRosterState>(
    () => taskRosterCache.get(taskId) ?? emptyState(taskStatusHint, coordinatorModeHint),
  );
  const seqRef = useRef(0);
  const usingActiveSnapshot = Boolean(activeSnapshot && activeSnapshot.taskId === taskId);

  const load = useCallback(async (signal?: AbortSignal) => {
    const seq = ++seqRef.current;
    setState((prev) => ({
      ...prev,
      loading: true,
      error: null,
      workersError: null,
    }));

    const [liveRes, detailRes, targetsRes] = await Promise.allSettled([
      listLiveWorkers(taskId, signal),
      fetchTaskDetail(taskId, signal),
      fetchCachedChatTargets(signal),
    ]);
    if (signal?.aborted || seqRef.current !== seq) return;

    const live = liveRes.status === "fulfilled" ? liveRes.value : null;
    const detail: TaskDetail | null = detailRes.status === "fulfilled" ? detailRes.value : null;
    const allTargets: ChatTargetInfo[] = targetsRes.status === "fulfilled" ? targetsRes.value : [];

    const liveFailed = liveRes.status === "rejected";
    const detailFailed = detailRes.status === "rejected";
    const targetsFailed = targetsRes.status === "rejected";
    const liveMeaningful = Boolean(live && !live.unsupported);

    if (!liveMeaningful && detailFailed && targetsFailed) {
      const reason = liveFailed
        ? errorText(liveRes.reason)
        : errorText(detailRes.reason);
      setState((prev) => ({
        ...prev,
        loading: false,
        error: reason,
      }));
      return;
    }

    const workers = liveMeaningful && live ? live.workers : [];
    const status = detail?.status ?? taskStatusHint ?? "";
    const isEmployeeMode =
      live?.coordinator_mode === "employee"
      || detail?.coordinator_mode === "employee"
      || coordinatorModeHint === "employee"
      || workers.length > 0;
    const hasHistoricalSteps = (detail?.steps?.length ?? 0) > 0;
    const taskTargets = allTargets.filter((t) => t.task_id === taskId);
    const stepAgents = filterTaskStepAgents(taskTargets, isEmployeeMode, hasHistoricalSteps);
    const managerId = detail?.manager_id || workers[0]?.manager_id || "manager";
    const managerName = detail?.manager_name?.trim() || "";

    const workersError = liveFailed ? errorText(liveRes.reason) : null;
    const next: TaskAgentsRosterState = {
      loading: false,
      loaded: true,
      error: null,
      workersError,
      projectId: detail?.project_id ?? null,
      status,
      isEmployeeMode,
      managerId,
      managerName,
      liveWorkers: workers,
      stepAgents,
    };
    taskRosterCache.set(taskId, next);
    setState(next);
  }, [taskId, taskStatusHint, coordinatorModeHint]);

  useEffect(() => {
    if (!expanded || usingActiveSnapshot) return;
    const ctrl = new AbortController();
    void load(ctrl.signal);
    return () => {
      ctrl.abort();
    };
  }, [expanded, usingActiveSnapshot, load]);

  useEffect(() => {
    if (!expanded || usingActiveSnapshot) return;
    return realtimeHub.subscribe(["live_worker.state", "live_worker.delta", "task.changed"], (topic, data) => {
      if (topic === "task.changed") {
        if (data.task_id === taskId) {
          void load();
        }
        return;
      }
      if (topic === "live_worker.delta") {
        const ev = data as unknown as LiveWorkerDeltaEvent;
        if (ev.task_id !== taskId || !ev.dispatch_id) return;
        const actKind =
          ev.kind === "tool_start" || ev.kind === "tool_end"
            ? ("tool" as const)
            : ev.kind === "thinking"
              ? ("thinking" as const)
              : ev.kind === "assistant"
                ? ("assistant" as const)
                : ev.kind === "done" || ev.kind === "error"
                  ? ("idle" as const)
                  : null;
        if (!actKind) return;
        const metaLabel =
          ev.meta && typeof ev.meta.label === "string"
            ? ev.meta.label
            : ev.meta && typeof ev.meta.name === "string"
              ? ev.meta.name
              : "";
        const rawSummary = String(metaLabel || ev.text || "").replace(/\s+/g, " ").trim().slice(0, 80);
        const ts = ev.ts || new Date().toISOString();
        setState((prev) => {
          let changed = false;
          const nextWorkers = prev.liveWorkers.map((w) => {
            if (w.dispatch_id !== ev.dispatch_id) return w;
            changed = true;
            if (actKind === "idle") {
              return {
                ...w,
                current_activity: null,
                current_activity_kind: "idle" as const,
                current_activity_started_at: null,
              };
            }
            const nextActivity = rawSummary || (actKind === "thinking" ? "Thinking…" : w.current_activity ?? null);
            const keepStart =
              w.current_activity_kind === actKind
              && (actKind !== "tool" || w.current_activity === nextActivity)
              && Boolean(w.current_activity_started_at);
            return {
              ...w,
              state: w.state === "idle" ? ("working" as const) : w.state,
              current_activity: nextActivity,
              current_activity_kind: actKind,
              current_activity_started_at: keepStart ? w.current_activity_started_at : ts,
            };
          });
          if (!changed) return prev;
          const updated: TaskAgentsRosterState = { ...prev, liveWorkers: nextWorkers };
          taskRosterCache.set(taskId, updated);
          return updated;
        });
        return;
      }
      const ev = data as unknown as LiveWorkerStateEvent;
      if (ev.task_id !== taskId) return;
      if (ev.worker && typeof ev.worker === "object") {
        const incoming = ev.worker;
        setState((prev) => {
          const exists = prev.liveWorkers.some((w) => w.dispatch_id === incoming.dispatch_id);
          const nextWorkers = exists
            ? prev.liveWorkers.map((w) => (w.dispatch_id === incoming.dispatch_id ? { ...w, ...incoming } : w))
            : [...prev.liveWorkers, incoming];
          const updated: TaskAgentsRosterState = { ...prev, liveWorkers: nextWorkers };
          taskRosterCache.set(taskId, updated);
          return updated;
        });
        return;
      }
      void load();
    });
  }, [expanded, usingActiveSnapshot, taskId, load]);

  const dismissError = useCallback(() => {
    setState((prev) => ({ ...prev, error: null, workersError: null }));
  }, []);

  return { state, load, dismissError, usingActiveSnapshot };
}

export function TaskAgentsToggleButton({
  taskId,
  taskLabel,
  expanded,
  onToggle,
  showLabel = false,
  className,
}: {
  taskId: string;
  taskLabel: string;
  expanded: boolean;
  onToggle: () => void;
  showLabel?: boolean;
  className?: string;
}) {
  const { tx } = useWorkLocale();
  const label = expanded
    ? tx(`收起任务 ${taskLabel} 的智能体`, `Collapse agents for ${taskLabel}`)
    : tx(`展开任务 ${taskLabel} 的智能体`, `Expand agents for ${taskLabel}`);

  const handleClick = (event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    onToggle();
  };

  return (
    <button
      type="button"
      data-task-agents-toggle={taskId}
      aria-expanded={expanded}
      aria-label={label}
      title={expanded ? tx("收起智能体", "Collapse agents") : tx("展开智能体", "Expand agents")}
      onClick={handleClick}
      className={cn(
        showLabel
          ? "inline-flex shrink-0 items-center gap-1 rounded-md border border-border/70 bg-background/60 px-2 py-1 text-xs font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground pointer-coarse:min-h-11"
          : "flex h-6 w-5 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground/80 transition-colors hover:bg-accent/75 hover:text-foreground",
        FOCUS,
        className,
      )}
    >
      {expanded
        ? <ChevronDown className="h-3 w-3 shrink-0" aria-hidden="true" />
        : <ChevronRight className="h-3 w-3 shrink-0" aria-hidden="true" />}
      {showLabel && <span>{tx("智能体", "Agents")}</span>}
    </button>
  );
}

export function TaskAgentsTree({
  taskId,
  expanded,
  taskStatusHint = "",
  coordinatorModeHint = null,
  isCurrentTask = false,
  selectedLiveWorkerDispatchId = null,
  selectedTaskAgentId = undefined,
  activeSnapshot = null,
  onSelectCoordinator,
  onSelectLiveWorker,
  onSelectStepAgent,
  className,
}: {
  taskId: string;
  expanded: boolean;
  taskStatusHint?: string;
  coordinatorModeHint?: string | null;
  isCurrentTask?: boolean;
  selectedLiveWorkerDispatchId?: string | null;
  selectedTaskAgentId?: string;
  activeSnapshot?: ActiveTaskAgentsSnapshot | null;
  onSelectCoordinator?: (taskId: string) => void;
  onSelectLiveWorker?: (taskId: string, worker: LiveWorkerSummary) => void;
  onSelectStepAgent?: (taskId: string, agentId: string) => void;
  className?: string;
}) {
  const { locale, tx } = useWorkLocale();
  const { projects } = useProjects();
  const projectNames = useMemo(
    () => new Map((projects ?? []).map((p) => [p.project_id, p.name])),
    [projects],
  );
  const { state, load, dismissError, usingActiveSnapshot } = useTaskAgentsRoster({
    taskId,
    expanded,
    taskStatusHint,
    coordinatorModeHint,
    activeSnapshot,
  });

  if (!expanded) return null;

  const status = usingActiveSnapshot && activeSnapshot ? activeSnapshot.status : state.status;
  const rootProjectId =
    (usingActiveSnapshot && activeSnapshot ? activeSnapshot.projectId : state.projectId) ?? null;
  const isEmployeeMode = usingActiveSnapshot && activeSnapshot
    ? activeSnapshot.isEmployeeMode
    : state.isEmployeeMode;
  const liveWorkers = usingActiveSnapshot && activeSnapshot
    ? activeSnapshot.liveWorkers
    : state.liveWorkers;
  const stepAgents = usingActiveSnapshot && activeSnapshot
    ? activeSnapshot.stepAgents
    : state.stepAgents;
  const coordinatorLabel = usingActiveSnapshot && activeSnapshot
    ? activeSnapshot.coordinatorLabel
    : isEmployeeMode
      ? formatEmployeeDisplayName({ id: state.managerId, name: state.managerName }, locale)
      : tx("规划者", "Planner");
  const isLoaded = usingActiveSnapshot || state.loaded;
  const isLoading = !usingActiveSnapshot && state.loading && !state.loaded;
  const isUnstarted = isUnstartedTask(status) && liveWorkers.length === 0 && stepAgents.length === 0;

  const coordinatorSelected =
    isCurrentTask && !selectedLiveWorkerDispatchId && !selectedTaskAgentId;

  return (
    <div
      role="group"
      data-task-agents-tree={taskId}
      aria-label={tx("任务智能体会话", "Task agent sessions")}
      onClick={(event) => event.stopPropagation()}
      className={cn(
        "ml-3.5 mt-0.5 space-y-0.5 border-l border-border/60 pl-2",
        className,
      )}
    >
      {isLoading ? (
        <div className="flex items-center gap-1.5 px-1.5 py-1 text-[11px] text-muted-foreground">
          <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
          <span>{tx("加载智能体…", "Loading agents…")}</span>
        </div>
      ) : state.error && !isLoaded ? (
        <div
          role="alert"
          className="flex items-center justify-between gap-1 rounded px-1.5 py-1 text-[11px] text-destructive"
        >
          <span className="min-w-0 truncate">{state.error}</span>
          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              onClick={() => void load()}
              className={cn("inline-flex items-center rounded px-1 py-0.5 underline-offset-2 hover:underline pointer-coarse:min-h-11 pointer-coarse:px-2", FOCUS)}
            >
              {tx("重试", "Retry")}
            </button>
            <button
              type="button"
              aria-label={tx("关闭错误", "Dismiss error")}
              onClick={dismissError}
              className={cn("inline-flex items-center justify-center rounded p-0.5 hover:bg-accent pointer-coarse:min-h-11 pointer-coarse:min-w-11", FOCUS)}
            >
              <X className="h-2.5 w-2.5" aria-hidden="true" />
            </button>
          </div>
        </div>
      ) : !isLoaded ? (
        <div className="flex items-center justify-between gap-1.5 px-1.5 py-1 text-[11px] text-muted-foreground">
          <span>{tx("尚未加载智能体", "Agents not loaded")}</span>
          <button
            type="button"
            data-task-agents-reload={taskId}
            onClick={() => void load()}
            className={cn(
              "inline-flex items-center rounded px-1 py-0.5 text-[11px] font-medium text-primary underline-offset-2 hover:underline pointer-coarse:min-h-11 pointer-coarse:px-2",
              FOCUS,
            )}
          >
            {tx("重新加载", "Reload")}
          </button>
        </div>
      ) : isUnstarted ? (
        <p data-task-agents-unstarted={taskId} className="px-1.5 py-1 text-[11px] text-muted-foreground">
          {tx("任务尚未启动，暂无智能体会话", "Task not started yet — no agent sessions")}
        </p>
      ) : (
        <>
          <a
            href={workTaskAgentHref(taskId, { kind: "coordinator" })}
            data-task-agent-kind="coordinator"
            data-task-agent-task={taskId}
            aria-current={coordinatorSelected ? "true" : undefined}
            onClick={(event) => {
              if (!onSelectCoordinator || !isPlainClick(event)) return;
              event.preventDefault();
              onSelectCoordinator(taskId);
            }}
            className={cn(
              "flex w-full min-w-0 items-center gap-1.5 rounded-md px-1.5 py-1 text-left text-[11px] transition-colors pointer-coarse:min-h-11",
              FOCUS,
              coordinatorSelected
                ? "bg-primary/12 font-medium text-primary"
                : "text-foreground/85 hover:bg-accent/70 hover:text-foreground",
            )}
          >
            <Bot className="h-3 w-3 shrink-0 text-primary" aria-hidden="true" />
            <span className="min-w-0 flex-1 truncate">{coordinatorLabel}</span>
            <span className="shrink-0 rounded bg-muted/75 px-1 py-0 text-[10px] text-muted-foreground">
              {isEmployeeMode ? tx("主会话", "Main") : tx("规划", "Planner")}
            </span>
          </a>

          {!usingActiveSnapshot && state.workersError && (
            <div
              role="alert"
              data-task-agents-workers-error={taskId}
              className="flex items-center justify-between gap-1 rounded px-1.5 py-1 text-[11px] text-destructive"
            >
              <span className="min-w-0 truncate">
                {tx(`执行席位加载失败：${state.workersError}`, `Failed to load workers: ${state.workersError}`)}
              </span>
              <div className="flex shrink-0 items-center gap-1">
                <button
                  type="button"
                  onClick={() => void load()}
                  className={cn("inline-flex items-center rounded px-1 py-0.5 underline-offset-2 hover:underline pointer-coarse:min-h-11 pointer-coarse:px-2", FOCUS)}
                >
                  {tx("重试", "Retry")}
                </button>
                <button
                  type="button"
                  aria-label={tx("关闭错误", "Dismiss error")}
                  onClick={dismissError}
                  className={cn("inline-flex items-center justify-center rounded p-0.5 hover:bg-accent pointer-coarse:min-h-11 pointer-coarse:min-w-11", FOCUS)}
                >
                  <X className="h-2.5 w-2.5" aria-hidden="true" />
                </button>
              </div>
            </div>
          )}

          <WorkSessionTree
            nodes={buildWorkerHierarchy(liveWorkers, projectNames)}
            taskId={taskId}
            rootProjectId={rootProjectId}
            isCurrentTask={isCurrentTask}
            selectedDispatchId={selectedLiveWorkerDispatchId}
            onSelectWorker={onSelectLiveWorker ? (node) => {
              if (node.rawWorker) {
                onSelectLiveWorker(taskId, node.rawWorker);
              }
            } : undefined}
          />

          {stepAgents.map((agent) => {
            const isSelectedStep =
              isCurrentTask && !selectedLiveWorkerDispatchId && selectedTaskAgentId === agent.id;
            return (
              <a
                key={agent.id}
                href={workTaskAgentHref(taskId, { kind: "step_agent", agentId: agent.id })}
                data-task-agent-kind="step_agent"
                data-step-agent-id={agent.id}
                aria-current={isSelectedStep ? "true" : undefined}
                onClick={(event) => {
                  if (!onSelectStepAgent || !isPlainClick(event)) return;
                  event.preventDefault();
                  onSelectStepAgent(taskId, agent.id);
                }}
                className={cn(
                  "flex w-full min-w-0 items-center gap-1.5 rounded-md px-1.5 py-1 text-left text-[11px] transition-colors pointer-coarse:min-h-11",
                  FOCUS,
                  isSelectedStep
                    ? "bg-primary/12 font-medium text-primary"
                    : "text-foreground/85 hover:bg-accent/70 hover:text-foreground",
                )}
              >
                {agent.kind === "reviewer" ? (
                  <ShieldCheck className="h-3 w-3 shrink-0 opacity-65" aria-hidden="true" />
                ) : (
                  <Cpu className="h-3 w-3 shrink-0 opacity-65" aria-hidden="true" />
                )}
                <span className="min-w-0 flex-1 truncate">{taskAgentShortLabel(agent, locale)}</span>
                <span className="shrink-0 rounded bg-muted/75 px-1 py-0 text-[10px] text-muted-foreground">
                  {agent.kind === "reviewer" ? tx("评审", "Review") : tx("步骤", "Step")}
                </span>
              </a>
            );
          })}
        </>
      )}
    </div>
  );
}
