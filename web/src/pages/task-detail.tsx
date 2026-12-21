import { RemoteLink } from "@/components/remote-link";
import { LiveActivityFeed } from "@/components/live-activity-feed";
import { activityKindIcon, formatTime } from "@/lib/activity";
import { TaskFailureHolds } from "@/components/task-failure-holds";
import { TaskChatEntry, useTaskChatTargets } from "@/components/task-chat-entry";
import { type CSSProperties, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  CheckCircle2,
  ChevronDown,
  Clock,
  AlertCircle,
  Loader2,
  FileCode,
  MessageSquare,
  Activity,
  Terminal,
  Bot,
  User,
  GitBranch,
  Network,
  Play,
  Pause,
  Settings2,
  Save,
  FolderOpen,
  Folder,
  RotateCcw,
  CirclePause,
  Hourglass,
  MessageCircleQuestionMark,
  MessagesSquare,
  Pencil,
  Lightbulb,
  Download,
  Archive,
  ArchiveRestore,
  Cpu,
  ScrollText,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ClampedText } from "@/components/clamped-text";
import { Markdown } from "@/components/markdown";
import { ScheduledBadge } from "@/components/scheduled-badge";
import { historyHref } from "@/pages/agent-history";
import {
  liveWorkerStateBadgeVariant,
  liveWorkerStateDotClass,
  liveWorkerStateLabel,
  liveWorkerVerdictLabel,
  liveWorkerVerdictVariant,
} from "@/components/live-worker-panel";
import { workTaskAgentHref } from "@/components/work-task-agents";
import { RunTree } from "@/components/run-tree";
import { TaskCostBreakdown } from "@/components/task-cost";
import { CheckpointUnfinished, StepConsults } from "@/components/task-advice";
import { CHECKPOINT_UNFINISHED, type ConsultTone, consultCard, consultLabel, consultPlaces, consultResult, consultTone,
         unfinishedCheckpoints } from "@/lib/consults";
import { ContinueAtCap, TaskSpendMeter } from "@/components/task-budget";
import { TaskRoleEditor } from "@/components/role-editor";
import { RoleStatsLine } from "@/components/role-stats";
import { RoleProfile, TaskAgentsSummary, TaskAgentsTab } from "@/components/task-agents-tab";
import { NodeCards } from "@/components/pipeline-node-card";
import { stepsNeedEvidence, useStepEvidence } from "@/lib/evidence";
import { PipelineToolbar } from "@/components/pipeline-toolbar";
import { TaskCollaborationScorecard } from "@/components/task-collaboration-scorecard";
import { useLocale } from "@/lib/i18n";
import { GateBadge, TaskGates } from "@/components/task-gates";
import { TaskWaits, WaitBadge } from "@/components/task-waits";
import { WAIT_STATES, waitAnchor } from "@/lib/waits";
import { TaskWorkspaceCard, TaskWorkspaces, WorktreeMarker } from "@/components/task-workspaces";
import { TaskRoomTab } from "@/components/task-room";
import { TaskMetricsCard } from "@/components/task-metrics-card";
import { downloadResultMarkdown, fileDeliveryDegradationText, fullResultMarkdown } from "@/lib/result-file";
import { TabStrip } from "@/components/tab-strip";
import { GATE_STATES, GATE_TURNS, gateAnchor, gateLook, gateTurn, stepAnchor } from "@/lib/gates";
import { useEventWindow } from "@/lib/use-event-window";
import { listLiveWorkers, type LiveWorkerSummary } from "@/lib/api-live-workers";
import { realtimeHub, type LiveWorkerStateEvent } from "@/lib/realtime-hub";
import { startRealtimeTopic } from "@/lib/polling";
import { useTaskRuns } from "@/lib/use-task-runs";
import { type NodeCard, type TaskRuns, gateCard, waitCard, nodeCardId, plannerCard, resultCard, stepCard, stepSpan } from "@/lib/node-cards";
import { FIT_PADDING, conditionNodes, conditionState, dependencyEdges, fitMinZoom, shownSteps, stepColumns, stepLevels, storeHideSkipped, storedHideSkipped } from "@/lib/pipeline-layout";
import { useFullScreen } from "@/lib/full-screen";
import { workspacesByStep } from "@/lib/workspaces";
import { type RoomFilter, roomNote } from "@/lib/room";
import { costBasis, costCaveats, formatUsd } from "@/lib/usage";
import { cn } from "@/lib/utils";
import { callV1 } from "@/lib/v1";
import {
  ReactFlow,
  Background,
  type Node,
  type NodeProps,
  type Edge,
  Controls,
  Handle,
  Position,
  useUpdateNodeInternals,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useProjects } from "@/lib/use-projects";
import {
  fetchChatHistory,
  watchChat,
  fetchTaskDetail,
  fetchTaskActivityWindow,
  fetchTaskConversation,
  type DbChatMessage,
  streamTaskActivity,
  stopTask,
  isActiveTask,
  reviewingRole,
  startTask,
  startReadyTask,
  READY_LABEL,
  READY_STATUS,
  updateTaskConfig,
  editTaskRequirement,
  renameTask,
  setTaskProject,
  fetchKnowledgeDrafts,
  type KnowledgeDraft,
  type TaskDetail,
  type Supplement,
  type ManagerAction,
  type TaskStep,
  type ConditionState,
  type PlannerRole,
  type RoleStats,
  type JournalEntry,
  type ProgressNote,
  type ActivityEvent,
  type GateState,
  type UserGate,
  type TaskWait,
  type AdvisorConsult,
} from "@/lib/api";

export type Tab = "overview" | "pipeline" | "room" | "agents" | "run-tree" | "sessions" | "conversation";
export const TASK_TABS: readonly Tab[] = ["overview", "pipeline", "room", "agents", "run-tree", "sessions", "conversation"];

/** The tab an address names; an unknown or missing one is the Overview. */
export function parseTab(value: string | null | undefined): Tab {
  return TASK_TABS.find((t) => t === value) ?? "overview";
}

function stepStatusIcon(status: string) {
  switch (status) {
    case "dispatched":
    case "running":
      return <Loader2 className="h-4 w-4 animate-spin text-primary" />;
    case "verified":
      return <CheckCircle2 className="h-4 w-4 text-success" />;
    case "completed":
      return <Clock className="h-4 w-4 text-primary" />;
    case "deciding":
      return <Clock className="h-4 w-4 text-warning" />;
    case "waiting_user":
      return <MessageCircleQuestionMark className="h-4 w-4 text-warning" />;
    case "consulting":
      return <Lightbulb className="h-4 w-4 text-primary" />;
    case "failed":
      return <AlertCircle className="h-4 w-4 text-destructive" />;
    default:
      return <Clock className="h-4 w-4 text-muted-foreground" />;
  }
}

function stepStatusBadge(status: string) {
  switch (status) {
    case "dispatched":
      return <Badge variant="default">Dispatched</Badge>;
    case "running":
      return <Badge variant="default">Running</Badge>;
    case "verified":
      return <Badge variant="success">Verified</Badge>;
    case "completed":
      // The Worker finished; the step is done only once it is accepted (verified).
      return <Badge variant="default">In review</Badge>;
    case "deciding":
      return <Badge variant="warning">Awaiting decision</Badge>;
    case "waiting_user":
      return <Badge variant="warning">Waiting for you</Badge>;
    case "consulting":
      // Waiting for the advisor's answer (the advisor RFC's words).
      return <Badge variant="default">请教中</Badge>;
    case "failed":
      return <Badge variant="destructive">Failed</Badge>;
    case "skipped":
      return <Badge variant="outline">Skipped</Badge>;
    default:
      return <Badge variant="outline">Pending</Badge>;
  }
}

function taskStatusBadge(status: string) {
  switch (status) {
    case "waiting":
      return <Badge variant="outline" className="text-sm">Waiting</Badge>;
    case "running":
    case "executing":
      return <Badge variant="default" className="text-sm">Running</Badge>;
    case "completed":
      return <Badge variant="success" className="text-sm">Completed</Badge>;
    case "failed":
      return <Badge variant="destructive" className="text-sm">Failed</Badge>;
    case "cancelled":
      return <Badge variant="outline" className="text-sm">Cancelled</Badge>;
    case "pending":
      return <Badge variant="warning" className="text-sm">Pending</Badge>;
    case "awaiting_budget":
      return <Badge variant="warning" className="text-sm">等你决定花费</Badge>;
    case "waiting_user":
      return <Badge variant="warning" className="text-sm">Waiting for you</Badge>;
    case READY_STATUS:
      return <Badge variant="outline" className="text-sm">{READY_LABEL}</Badge>;
    default:
      return <Badge variant="outline" className="text-sm">{status}</Badge>;
  }
}

const PHASE_CONFIG: Record<string, { label: string; icon: typeof Clock; color: string }> = {
  pending: { label: "Pending", icon: Clock, color: "text-muted-foreground" },
  planning: { label: "Planning", icon: Bot, color: "text-blue-500" },
  coordinating: { label: "Coordinating", icon: Bot, color: "text-primary" },
  executing: { label: "Worker Executing", icon: Terminal, color: "text-primary" },
  verifying: { label: "Verifying", icon: CheckCircle2, color: "text-amber-500" },
  completed: { label: "Completed", icon: CheckCircle2, color: "text-success" },
  failed: { label: "Failed", icon: AlertCircle, color: "text-destructive" },
  waiting: { label: "Waiting", icon: Hourglass, color: "text-muted-foreground" },
};

const OPEN_WAIT = new Set<TaskWait["state"]>(["waiting", "ready", "timed_out", "cancel_requested"]);

/** The phase label while the task status is waiting: the open wait's topic, preferring one still waiting. */
function waitingPhaseLabel(waits: TaskWait[] | undefined): string {
  const rows = waits ?? [];
  const waiting = rows.filter((wait) => wait.state === "waiting");
  const topics = (waiting.length ? waiting : rows.filter((wait) => OPEN_WAIT.has(wait.state)))
    .map((wait) => wait.topic.trim())
    .filter(Boolean);
  return topics.length ? `Waiting: ${topics.join(", ")}` : PHASE_CONFIG.waiting.label;
}

/** Employee-mode status badge in the Task Detail header (replaces legacy Planner `Pending`). */
export function employeePhaseBadge(
  task: Pick<TaskDetail, "task_id" | "status" | "phase" | "waits">,
  liveWorkers: LiveWorkerSummary[],
  tx: (zh: string, en: string) => string,
) {
  if (task.status === "waiting_user" || task.status === "awaiting_budget") {
    return null;
  }
  if (task.status === "waiting") {
    return phaseBadge(task, false);
  }
  const scoped = liveWorkers.filter((w) => w.task_id === task.task_id);
  const running = scoped.filter((w) => w.state === "working" || w.state === "starting").length;
  const stopping = scoped.filter((w) => w.state === "stopping").length;
  const idle = scoped.filter((w) => w.state === "idle").length;
  let label: string;
  if (running > 0) {
    label = tx(`${running} 位执行中`, `${running} working`);
  } else if (stopping > 0) {
    label = tx(`${stopping} 位停止中`, `${stopping} stopping`);
  } else if (task.phase === "coordinating" || task.phase === "working" || idle > 0) {
    label = tx("Bot 协调中", "Coordinating");
  } else {
    label = tx("等待 Bot 响应", "Waking coordinator");
  }
  return (
    <div className="flex items-center gap-1.5">
      <Loader2 className="h-4 w-4 motion-safe:animate-spin text-primary" aria-hidden="true" />
      <span className="text-sm font-medium text-primary">{label}</span>
    </div>
  );
}

/** The task's phase. A waiting task names its wait; the icon spins only while a Worker or the Planner runs. */
function phaseBadge(task: Pick<TaskDetail, "status" | "phase" | "waits">, live: boolean) {
  const waiting = task.status === "waiting";
  const phase = waiting ? "waiting" : (task.phase || "pending");
  const cfg = PHASE_CONFIG[phase] || PHASE_CONFIG.pending;
  const Icon = cfg.icon;
  return (
    <div className="flex items-center gap-1.5">
      {live && (phase === "planning" || phase === "executing" || phase === "coordinating") ? (
        <Loader2 className={cn("h-4 w-4 animate-spin", cfg.color)} />
      ) : (
        <Icon className={cn("h-4 w-4", cfg.color)} />
      )}
      <span className={cn("text-sm font-medium", cfg.color)}>{waiting ? waitingPhaseLabel(task.waits) : cfg.label}</span>
    </div>
  );
}

function formatDuration(start: string | null, end: string | null) {
  if (!start) return "-";
  const s = new Date(start).getTime();
  const e = end ? new Date(end).getTime() : Date.now();
  const sec = Math.floor((e - s) / 1000);
  if (sec < 60) return `${sec}s`;
  const min = Math.floor(sec / 60);
  return `${min}m ${sec % 60}s`;
}

// --- Overview Tab ---

/** The config text as an object, or null when it is not a JSON object. */
function parseConfig(text: string): Record<string, unknown> | null {
  try {
    const value: unknown = JSON.parse(text.trim() || "{}");
    return value !== null && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

/** How a change came, in words. */
function viaLabel(via: string): string {
  if (via === "chat") return "Chat";
  if (via === "task_page") return "task page";
  if (via === "created") return "created";
  if (via === "gate") return "gate conclusion";
  if (via.startsWith("manager:")) return `Manager (${via.slice("manager:".length)})`;
  return via || "—";
}

const TITLE_MAX_CHARS = 60;

/** The task page's heading: the task's name, with a pencil to rename it (any status); Enter or Save stores the new
 * title, Esc cancels, and the server's refusal is shown beside the input. */
function TaskHeading({ task, taskId, onRenamed, className }: {
  task: TaskDetail | null; taskId: string; onRenamed: () => void; className?: string;
}) {
  const name = task?.name || task?.requirement || taskId;
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  const cancel = () => { setEditing(false); setError(""); };
  const save = async () => {
    if (saving || !text.trim()) return;
    setSaving(true);
    setError("");
    try {
      await renameTask(taskId, text);
      setEditing(false);
      onRenamed();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  if (editing) {
    return (
      <div className={className}>
        <div className="flex items-center gap-2">
          <Input
            autoFocus
            value={text}
            maxLength={TITLE_MAX_CHARS}
            aria-label="Task title"
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") { e.preventDefault(); void save(); }
              else if (e.key === "Escape") cancel();
            }}
            className="h-8 text-base font-semibold"
          />
          <Button type="button" size="sm" onClick={() => void save()} disabled={saving || !text.trim()}>
            {saving ? <Loader2 className="h-3 w-3 animate-spin" /> : <Save className="h-3 w-3" />}
            Save
          </Button>
        </div>
        {error && <p role="alert" className="mt-1 text-xs text-destructive">{error}</p>}
      </div>
    );
  }
  return (
    <div className={cn("flex items-center gap-1.5", className)}>
      {/* A phone has the width for two lines, not one cut short. */}
      <h1 className="text-lg font-semibold leading-tight truncate max-sm:line-clamp-2 max-sm:whitespace-normal max-sm:break-words">{name}</h1>
      {task?.workflow && <Badge variant="outline">{task.workflow.name}</Badge>}
      {task && (
        <button
          type="button"
          aria-label="Rename task"
          title="Rename task"
          onClick={() => { setText(task.title || task.name); setError(""); setEditing(true); }}
          className="shrink-0 rounded-md p-1 text-muted-foreground pointer-coarse:-m-[11px] pointer-coarse:p-[15px] hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      )}
    </div>
  );
}

/** A started task's requirement: the current text, its earlier versions, and an edit its Planner gets in a turn. */
function TaskRequirement({ task }: { task: TaskDetail }) {
  const versions = task.requirement_versions ?? [];
  // Starting or running, whatever its Planner is doing; one not started edits it above.
  const editable = isActiveTask(task);
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(task.requirement);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  const save = async () => {
    setSaving(true);
    setError("");
    try {
      await editTaskRequirement(task.task_id, text);
      setEditing(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="mt-1 space-y-2">
      {editing ? (
        <>
          <textarea
            value={text}
            onChange={(e) => setText(e.target.value)}
            rows={4}
            aria-label="Requirement"
            className="w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50"
          />
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={save}
              disabled={saving || !text.trim() || text === task.requirement}
              className="flex items-center gap-1.5 rounded-md bg-primary px-3 py-1 text-xs text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50"
            >
              {saving ? <Loader2 className="h-3 w-3 animate-spin" /> : <Save className="h-3 w-3" />}
              Save
            </button>
            <button
              type="button"
              onClick={() => { setEditing(false); setText(task.requirement); setError(""); }}
              className="rounded-md border border-border px-3 py-1 text-xs text-muted-foreground hover:text-foreground"
            >
              Cancel
            </button>
            <span className="text-xs text-muted-foreground">The Planner gets the change and decides whether to re-plan.</span>
          </div>
        </>
      ) : (
        <div className="flex items-start justify-between gap-3">
          <p className="text-sm whitespace-pre-wrap">{task.requirement}</p>
          {editable && (
            <button
              type="button"
              onClick={() => { setText(task.requirement); setEditing(true); }}
              className="shrink-0 rounded-md border border-border px-2 py-0.5 text-xs text-muted-foreground hover:text-foreground"
            >
              Edit
            </button>
          )}
        </div>
      )}
      {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
      {versions.length > 1 && (
        <details className="text-xs">
          <summary className="cursor-pointer text-muted-foreground">History ({versions.length} versions)</summary>
          <ol className="mt-2 space-y-2">
            {[...versions].reverse().map((v) => (
              <li key={v.version} className="rounded-md border border-border px-3 py-2">
                <p className="text-muted-foreground">
                  Version {v.version} · {viaLabel(v.via)} · {new Date(v.created_at).toLocaleString()}
                  {v.version > 1 && !v.delivered_at && " · not yet seen by the Planner"}
                </p>
                <p className="mt-1 whitespace-pre-wrap text-foreground">{v.text}</p>
              </li>
            ))}
          </ol>
        </details>
      )}
    </div>
  );
}

/** What the user added to the task while it ran, oldest first; every later Worker and Reviewer sees them. */
function TaskSupplements({ supplements }: { supplements: Supplement[] }) {
  if (!supplements.length) return null;
  return (
    <div>
      <label className="text-xs font-medium text-muted-foreground">Supplements ({supplements.length})</label>
      <ol className="mt-1 space-y-2">
        {supplements.map((s, i) => (
          <li key={`${s.created_at}-${i}`} className="rounded-md border border-border px-3 py-2 text-sm">
            <p className="whitespace-pre-wrap">{s.text}</p>
            <p className="mt-1 text-xs text-muted-foreground">
              {viaLabel(s.via)} · {new Date(s.created_at).toLocaleString()}
              {!s.delivered_at && " · not yet seen by the Planner"}
            </p>
          </li>
        ))}
      </ol>
    </div>
  );
}

/** What a Manager action did, in a few words: its tool's action, or the tool. */
function managerActionLabel(action: ManagerAction): string {
  const tool = action.tool.replace(/^looper_/, "").replace(/_/g, " ");
  const verb = typeof action.arguments.action === "string" ? `: ${action.arguments.action}` : "";
  return `${tool}${verb}`;
}

const URL_PATTERN = /^https?:\/\/\S+$/;

/** Under the title: which Manager created the task and from which template; nothing for a plain default one. */
function TaskCreatedBy({ task, className }: { task: TaskDetail; className?: string }) {
  const template = task.template ?? null;
  const managerId = task.manager_id ?? "manager";
  if (managerId === "manager" && !template) return null;
  return (
    <div className={cn("mt-1 text-xs text-muted-foreground", className)}>
      <p>
        Created by {task.manager_name || managerId}
        {template && <> · template {template.name}</>}
      </p>
      {template && (
        <details className="mt-1">
          <summary className="cursor-pointer">Template inputs</summary>
          <ul className="mt-1 space-y-0.5">
            {template.inputs.map((input) => (
              <li key={input.key}>
                {input.label}:{" "}
                {URL_PATTERN.test(input.value) ? (
                  <RemoteLink href={input.value} className="text-primary underline">
                    {input.value}
                  </RemoteLink>
                ) : (
                  <span className="text-foreground">{input.value}</span>
                )}
              </li>
            ))}
          </ul>
          {template.planner_instructions && (
            <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-muted px-3 py-2 font-mono">
              {template.planner_instructions}
            </pre>
          )}
        </details>
      )}
    </div>
  );
}

/** What the Manager did to the task through its tools, newest first ("由管家操作"). */
function TaskManagerActions({ actions, managerId, managerName }: {
  actions: ManagerAction[]; managerId?: string; managerName?: string | null;
}) {
  if (!actions.length) return null;
  return (
    <div>
      <label className="text-xs font-medium text-muted-foreground">By the Manager (由管家操作)</label>
      <ul className="mt-1 space-y-1 text-xs">
        {actions.map((a, i) => (
          <li key={`${a.created_at}-${i}`} className="flex flex-wrap items-center gap-x-2 text-muted-foreground">
            <span className="text-foreground">{managerActionLabel(a)}</span>
            {a.status === "needs_confirmation" ? (
              <Badge variant="outline">asked to confirm</Badge>
            ) : a.confirmation_id ? (
              <Badge variant="outline">confirmed</Badge>
            ) : null}
            <span>
              {a.client_name ? `loopercli · ${a.client_name}` : a.channel || "—"} · {new Date(a.created_at).toLocaleString()}
              {a.manager_id && a.manager_id !== "manager" && (
                <> · {a.manager_id === managerId && managerName ? managerName : a.manager_id}</>
              )}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function TaskConfigSection({ task }: { task: TaskDetail }) {
  const isInit = task.status === "init";
  const [editReq, setEditReq] = useState(task.requirement);
  const [editWorkDir, setEditWorkDir] = useState(task.work_dir || "");
  const [editConfig, setEditConfig] = useState(JSON.stringify(task.config || {}, null, 2));
  const [saving, setSaving] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [saveError, setSaveError] = useState("");

  useEffect(() => {
    setEditReq(task.requirement);
    setEditWorkDir(task.work_dir || "");
    setEditConfig(JSON.stringify(task.config || {}, null, 2));
    setDirty(false);
  }, [task.requirement, task.work_dir, task.config]);

  const handleSave = async () => {
    if (!editWorkDir.trim()) {
      setSaveError("A work directory is required.");
      return;
    }
    const parsedConfig = parseConfig(editConfig);
    if (!parsedConfig) {
      setSaveError("Config must be a JSON object, such as {}.");
      return;
    }
    setSaving(true);
    setSaveError("");
    try {
      await updateTaskConfig(task.task_id, {
        requirement: editReq !== task.requirement ? editReq : undefined,
        work_dir: editWorkDir !== (task.work_dir || "") ? editWorkDir : undefined,
        config: parsedConfig,
      });
      setDirty(false);
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div>
      <div className="flex items-center justify-between mb-2">
        <h3 className="text-sm font-semibold flex items-center gap-1.5">
          <Settings2 className="h-4 w-4" />
          Task Configuration
        </h3>
        {isInit && dirty && (
          <button
            type="button"
            onClick={handleSave}
            disabled={saving}
            className="flex items-center gap-1.5 rounded-md bg-primary px-3 py-1 text-xs text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50"
          >
            {saving ? <Loader2 className="h-3 w-3 animate-spin" /> : <Save className="h-3 w-3" />}
            Save
          </button>
        )}
      </div>
      <div className="rounded-lg border border-border bg-card p-4 space-y-4">
        <div>
          <label className="text-xs font-medium text-muted-foreground">Requirement</label>
          {isInit ? (
            <textarea
              value={editReq}
              onChange={(e) => { setEditReq(e.target.value); setDirty(true); }}
              rows={3}
              className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary/50 resize-none"
            />
          ) : (
            <TaskRequirement task={task} />
          )}
        </div>
        <TaskSupplements supplements={task.supplements ?? []} />
        <TaskManagerActions actions={task.manager_actions ?? []} managerId={task.manager_id} managerName={task.manager_name} />
        <div>
          <label className="text-xs font-medium text-muted-foreground flex items-center gap-1">
            <FolderOpen className="h-3 w-3" />
            Work Directory
          </label>
          {isInit ? (
            <input
              type="text"
              value={editWorkDir}
              onChange={(e) => { setEditWorkDir(e.target.value); setDirty(true); }}
              placeholder="~/projects/my-app (required)"
              className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-primary/50"
            />
          ) : (
            <p className="mt-1 break-all text-sm font-mono">{task.work_dir || "—"}</p>
          )}
        </div>
        <div>
          <label className="text-xs font-medium text-muted-foreground">Config (JSON)</label>
          {isInit ? (
            <textarea
              value={editConfig}
              onChange={(e) => { setEditConfig(e.target.value); setDirty(true); }}
              rows={4}
              className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-xs font-mono focus:outline-none focus:ring-2 focus:ring-primary/50 resize-none"
            />
          ) : (
            <pre className="mt-1 text-xs font-mono whitespace-pre-wrap bg-muted rounded-lg px-3 py-2">
              {JSON.stringify(task.config || {}, null, 2)}
            </pre>
          )}
        </div>
        {saveError && <p role="alert" className="text-xs text-destructive">{saveError}</p>}
        {isInit && (
          <p className="text-xs text-muted-foreground">
            Edit the configuration above, then click <strong>Start</strong> to begin execution.
          </p>
        )}
      </div>
    </div>
  );
}

/** Take the user to a gate's place on the Overview: its panel or closed line (opened), else its row in Steps. */
function showGate(step: TaskStep) {
  const anchor = step.kind === "wait" ? waitAnchor(step.step_key) : gateAnchor(step.step_key);
  const place = document.getElementById(anchor) ?? document.getElementById(stepAnchor(step.id));
  if (!place) return;
  if (place instanceof HTMLDetailsElement) place.open = true;
  place.scrollIntoView({ block: "start" });
  const target = place instanceof HTMLDetailsElement ? place.querySelector("summary") : place;
  target?.focus({ preventScroll: true });
}

/** How long a step took, or has run while its task runs (`stepSpan`); nothing before it started. */
function StepSpan({ step, active }: { step: TaskStep; active: boolean }) {
  const span = stepSpan(step, active);
  return span && <span className="text-xs tabular-nums text-muted-foreground">{span.label} {span.text}</span>;
}

function employeeStatusLabel(
  status: string,
  isActive: boolean,
  tx: (zh: string, en: string) => string,
): string {
  if (isActive) return tx("协调器运行中", "Coordinator active");
  switch (status) {
    case "completed":
      return tx("已完成", "Completed");
    case "failed":
      return tx("失败", "Failed");
    case "stopped":
      return tx("已停止", "Stopped");
    case "cancelled":
      return tx("已取消", "Cancelled");
    case "init":
    case "draft":
      return tx("待开始", "Ready");
    case "waiting":
      return tx("等待中", "Waiting");
    case "pending":
      return tx("排队中", "Pending");
    default:
      return status;
  }
}

/** Immediate execution visibility for employee-mode tasks when static Planner steps are absent. */
function EmployeeExecutionSummary({
  task,
  liveWorkers,
  liveWorkersLoaded,
  liveWorkersError = "",
  taskRuns,
  isActive,
  onOpenRunTree,
  onRetryLiveWorkers,
}: {
  task: TaskDetail;
  liveWorkers: LiveWorkerSummary[];
  liveWorkersLoaded: boolean;
  liveWorkersError?: string;
  taskRuns: TaskRuns | null;
  isActive: boolean;
  onOpenRunTree?: () => void;
  onRetryLiveWorkers?: () => void;
}) {
  const { locale, tx } = useLocale();
  const coordinatorRuns = taskRuns?.planner ?? [];
  const latestCoordinator = coordinatorRuns[coordinatorRuns.length - 1] ?? null;
  const workingCount = liveWorkers.filter((w) => w.state === "starting" || w.state === "working").length;
  const idleCount = liveWorkers.filter((w) => w.state === "idle").length;
  const completedCount = liveWorkers.filter((w) => w.state === "released").length;
  const failedCount = liveWorkers.filter((w) => w.state === "failed").length;

  return (
    <section
      aria-labelledby="task-employee-execution-title"
      data-employee-execution-summary=""
      className="rounded-lg border border-border bg-card p-4 space-y-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <Bot className="h-4 w-4 text-primary" aria-hidden="true" />
          <h3 id="task-employee-execution-title" className="text-sm font-semibold">
            {tx("Bot 协调与 Worker 进展", "Bot Coordinator & Worker Progress")}
          </h3>
          <Badge variant={isActive ? "default" : task.status === "completed" ? "success" : task.status === "failed" ? "destructive" : "outline"}>
            {employeeStatusLabel(task.status, isActive, tx)}
          </Badge>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-xs">
          {latestCoordinator && (
            <a
              href={historyHref(latestCoordinator.agent_id, task.task_id)}
              data-coordinator-trace-link=""
              className="inline-flex items-center gap-1 rounded-md border border-border/70 bg-muted/40 px-2 py-1 font-medium text-primary transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
            >
              <ScrollText className="h-3 w-3 shrink-0" aria-hidden="true" />
              <span>{tx("协调器轨迹", "Coordinator Trace")}</span>
            </a>
          )}
          {onOpenRunTree && (
            <button
              type="button"
              data-open-run-tree=""
              onClick={onOpenRunTree}
              className="inline-flex items-center gap-1 rounded-md border border-border/70 bg-muted/40 px-2 py-1 font-medium text-foreground transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
            >
              <Network className="h-3 w-3 shrink-0 text-primary" aria-hidden="true" />
              <span>{tx("运行树与轨迹", "Run tree & traces")}</span>
            </button>
          )}
          <a
            href={`#work/task/${encodeURIComponent(task.task_id)}`}
            className="inline-flex items-center text-primary underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
          >
            {tx("在工作台查看", "Open in Work")}
          </a>
        </div>
      </div>

      {liveWorkersError && (
        <div
          role="alert"
          data-employee-workers-error=""
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"
        >
          <span className="break-words">
            {tx(`无法读取执行席位状态：${liveWorkersError}`, `Could not load Live Worker status: ${liveWorkersError}`)}
          </span>
          {onRetryLiveWorkers && (
            <button
              type="button"
              onClick={onRetryLiveWorkers}
              className="inline-flex shrink-0 items-center rounded px-2 py-0.5 font-medium underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
            >
              {tx("重试", "Retry")}
            </button>
          )}
        </div>
      )}

      {liveWorkers.length > 0 ? (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <span>{tx(`共 ${liveWorkers.length} 个 Live Worker 席位`, `${liveWorkers.length} Live Worker seat${liveWorkers.length === 1 ? "" : "s"}`)}</span>
            {workingCount > 0 && <span>· {tx(`${workingCount} 运行中`, `${workingCount} working`)}</span>}
            {idleCount > 0 && <span>· {tx(`${idleCount} 待命保活`, `${idleCount} idle`)}</span>}
            {completedCount > 0 && <span>· {tx(`${completedCount} 已释放`, `${completedCount} released`)}</span>}
            {failedCount > 0 && <span className="text-destructive">· {tx(`${failedCount} 失败`, `${failedCount} failed`)}</span>}
          </div>
          <ul className="divide-y divide-border rounded-md border border-border bg-background/50">
            {liveWorkers.map((worker) => (
              <li
                key={worker.dispatch_id}
                data-overview-live-worker={worker.dispatch_id}
                className="flex flex-wrap items-start justify-between gap-2 px-3 py-2.5 text-xs"
              >
                <div className="min-w-0 flex-1 space-y-1">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="inline-flex items-center gap-1 font-mono font-medium text-foreground">
                      <Cpu className="h-3 w-3 shrink-0 text-muted-foreground" aria-hidden="true" />
                      {worker.seat_key}
                    </span>
                    <Badge variant="outline" className="text-[11px]">
                      {worker.role_kind === "review"
                        ? (worker.review_mode === "async" ? tx("异步跟审", "Async Shadow") : tx("评审", "Review"))
                        : (worker.role_key || tx("执行席位", "Worker"))}
                    </Badge>
                    <Badge variant={liveWorkerStateBadgeVariant(worker.state)} className="gap-1 text-[11px]">
                      <span
                        aria-hidden="true"
                        className={cn(
                          "h-1.5 w-1.5 rounded-full",
                          liveWorkerStateDotClass(worker.state),
                          worker.state === "working" && "motion-safe:animate-pulse",
                        )}
                      />
                      <span>{liveWorkerStateLabel(worker.state, locale)}</span>
                    </Badge>
                    {worker.review_verdict && (
                      <Badge variant={liveWorkerVerdictVariant(worker.review_verdict)} className="text-[11px]">
                        {liveWorkerVerdictLabel(worker.review_verdict, locale)}
                      </Badge>
                    )}
                    <span className="tabular-nums text-muted-foreground">
                      {tx(`${worker.turn_count} 轮`, `${worker.turn_count} turn${worker.turn_count === 1 ? "" : "s"}`)}
                    </span>
                  </div>
                  {(worker.last_summary || worker.title) && (
                    <p className="line-clamp-2 break-words text-muted-foreground">
                      {worker.last_summary || worker.title}
                    </p>
                  )}
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  <a
                    href={workTaskAgentHref(task.task_id, { kind: "live_worker", dispatchId: worker.dispatch_id })}
                    data-overview-worker-session={worker.dispatch_id}
                    aria-label={tx(`查看 ${worker.seat_key} 会话`, `Open session for ${worker.seat_key}`)}
                    className="inline-flex shrink-0 items-center gap-1 rounded-md border border-primary/40 bg-primary/10 px-2 py-1 font-medium text-primary transition-colors hover:bg-primary/20 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
                  >
                    <MessageSquare className="h-3 w-3 shrink-0" aria-hidden="true" />
                    <span>{tx("查看会话", "Session")}</span>
                  </a>
                  <a
                    href={historyHref(`live-${worker.dispatch_id}`, task.task_id)}
                    data-overview-worker-trace={worker.dispatch_id}
                    aria-label={tx(`查看 ${worker.seat_key} 执行轨迹`, `Inspect trace for ${worker.seat_key}`)}
                    className="inline-flex shrink-0 items-center gap-1 rounded-md border border-border/70 bg-card px-2 py-1 font-medium text-primary transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
                  >
                    <ScrollText className="h-3 w-3 shrink-0" aria-hidden="true" />
                    <span>{tx("执行轨迹", "Trace")}</span>
                  </a>
                </div>
              </li>
            ))}
          </ul>
        </div>
      ) : liveWorkersError ? null : !liveWorkersLoaded ? (
        <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
          {tx("正在读取执行席位状态…", "Loading Live Worker status…")}
        </p>
      ) : isActive ? (
        <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin text-primary" aria-hidden="true" />
          {tx(
            "Bot 协调器正在分析任务并调度执行，当前尚未派生独立 Live Worker 席位。",
            "Bot Coordinator is actively working; no separate Live Worker seats spawned yet.",
          )}
        </p>
      ) : (
        <p className="text-xs text-muted-foreground">
          {tx(
            "本次任务由 Bot 协调器直接处理，未派生独立 Live Worker 席位。",
            "Handled directly by the Bot Coordinator (no separate Live Worker seats spawned).",
          )}
        </p>
      )}
    </section>
  );
}

function OverviewTab({
  task,
  liveWorkers = [],
  liveWorkersLoaded = true,
  liveWorkersError = "",
  taskRuns = null,
  onContinued,
  onOpenAgents,
  onOpenRunTree,
  onRetryLiveWorkers,
  onRoleEdited,
  onGateChanged,
  gateFocus,
  onGateShown,
}: {
  task: TaskDetail;
  liveWorkers?: LiveWorkerSummary[];
  liveWorkersLoaded?: boolean;
  liveWorkersError?: string;
  taskRuns?: TaskRuns | null;
  onContinued: () => void;
  onOpenAgents: () => void;
  onOpenRunTree?: () => void;
  onRetryLiveWorkers?: () => void;
  /** After the user saved a new version of one of the task's roles. */
  onRoleEdited: () => void;
  /** After the user wrote in a gate or ended its discussion, with the gate as the server answered. */
  onGateChanged: (gate: UserGate) => void;
  /** The gate step the Pipeline asked to show, until it is shown. */
  gateFocus: TaskStep | null;
  onGateShown: () => void;
}) {
  const { tx } = useLocale();
  useEffect(() => {
    if (!gateFocus) return;
    showGate(gateFocus);
    onGateShown();
  }, [gateFocus, onGateShown]);
  const isEmployeeTask = task.coordinator_mode === "employee";
  const steps = task.steps || [];
  // A gate step shows its gate's state, or whose turn it is while it is discussed.
  const gates = new Map((task.gates ?? []).map((gate) => [gate.step_id, gate]));
  const waits = new Map((task.waits ?? []).map((wait) => [wait.step_id, wait]));
  const gateOf = (step: TaskStep) => (step.kind === "gate" ? gates.get(step.id) : undefined);
  const stepIcon = (step: TaskStep, gate = gateOf(step)) =>
    step.kind === "wait" ? <Hourglass className={cn("h-4 w-4", WAIT_STATES[waits.get(step.id)?.state ?? "pending"].tone)} aria-hidden="true" /> :
    gate ? <CirclePause className={cn("h-4 w-4", gateLook(gate, isActive).tone)} aria-hidden="true" /> : stepStatusIcon(step.status);
  const stepBadge = (step: TaskStep, gate = gateOf(step)) =>
    step.kind === "wait" ? <WaitBadge state={waits.get(step.id)?.state ?? "pending"} /> :
    gate ? <GateBadge gate={gate} active={isActive} /> : stepStatusBadge(step.status);
  // Done means accepted (verified); a step in review is not done yet. A dropped (skipped) step is not counted, nor is
  // a cancelled gate (its step is verified, but nothing was settled).
  const cancelledGate = (s: TaskStep) => gateOf(s)?.state === "cancelled";
  const planned = steps.filter((s) => s.status !== "skipped" && !cancelledGate(s));
  const done = planned.filter((s) => s.status === "verified").length;
  const inReview = planned.filter((s) => s.status === "completed").length;
  const dropped = steps.filter((s) => s.status === "skipped").length;
  const cancelledGates = steps.filter(cancelledGate).length;
  const isActive = isActiveTask(task);
  const worktrees = workspacesByStep(task);
  const unfinished = unfinishedCheckpoints(task.advisor?.consults ?? []);

  return (
    <div className="space-y-6 p-5">
      <TaskGates task={task} onChanged={onGateChanged} />
      <TaskWaits task={task} onChanged={onContinued} />
      {task.status === "failed" && (task.fail_kind === "environment" || task.fail_kind === "quota_exhausted") &&
        <p role="status" className="text-sm text-destructive">{task.fail_kind === "environment" ? "运行环境需要修复后重启任务。" : "额度等待已达到任务时限。"}</p>}
      {task.status === "stopped" && task.fail_kind === "planner_request_cap" &&
        <p role="status" className="text-sm text-warning">规划在 Planner 的模型请求上限（max_turns）处暂停，任务没有失败：点 Start 从停下的地方继续规划（自动续跑次数重新计算）；也可以先在 Settings → Roles 调高 Planner 的 max_turns。</p>}
      {task.status === "failed" && task.fail_kind === "task_budget" && (
        <ContinueAtCap
          taskId={task.task_id}
          projectName={task.project_name}
          spent={task.cost?.cost_usd ?? 0}
          cap={task.task_budget_usd}
          ownCap={task.own_budget_usd != null}
          onContinued={onContinued}
        />
      )}
      <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-6">
        <div className="rounded-lg border border-border bg-card p-4">
          <p className="text-xs text-muted-foreground">Status</p>
          <div className="mt-1">{taskStatusBadge(task.status)}</div>
        </div>
        <div className="rounded-lg border border-border bg-card p-4">
          <p className="text-xs text-muted-foreground">{isActive ? "Phase" : "Last phase"}</p>
          <div className="mt-1">
            {isActive && isEmployeeTask
              ? (employeePhaseBadge(task, liveWorkers, tx) ?? phaseBadge(task, isActive))
              : phaseBadge(task, isActive)}
          </div>
        </div>
        <div className="rounded-lg border border-border bg-card p-4">
          <p className="text-xs text-muted-foreground">Created</p>
          <p className="mt-1 text-sm font-medium">{formatTime(task.created_at)}</p>
        </div>
        <div className="rounded-lg border border-border bg-card p-4">
          <p className="text-xs text-muted-foreground">Duration</p>
          <p className="mt-1 text-sm font-medium">
            {formatDuration(task.created_at, task.completed_at)}
          </p>
        </div>
        <div className="rounded-lg border border-border bg-card p-4" data-overview-workers-kpi="">
          {isEmployeeTask && steps.length === 0 ? (
            <>
              <p className="text-xs text-muted-foreground">{tx("执行席位", "Live Workers")}</p>
              <p className="mt-1 text-sm font-medium">
                {!liveWorkersLoaded || liveWorkersError
                  ? "–"
                  : liveWorkers.length > 0
                    ? (() => {
                        const activeWorkers = liveWorkers.filter((w) => w.state === "starting" || w.state === "working" || w.state === "idle").length;
                        return activeWorkers > 0
                          ? tx(`${activeWorkers} 活跃 / 共 ${liveWorkers.length}`, `${activeWorkers} active / ${liveWorkers.length}`)
                          : tx(`${liveWorkers.length} 个席位`, `${liveWorkers.length} worker${liveWorkers.length === 1 ? "" : "s"}`);
                      })()
                    : isActive
                      ? tx("协调器运行中", "Coordinator active")
                      : tx("0 个席位", "0 workers")}
              </p>
            </>
          ) : (
            <>
              <p className="text-xs text-muted-foreground">Steps</p>
              <p className="mt-1 text-sm font-medium">
                {steps.length > 0 ? `${done}/${planned.length} done` : "No steps yet"}
              </p>
              {(inReview > 0 || dropped > 0 || cancelledGates > 0) && (
                <p className="mt-0.5 text-xs text-muted-foreground">
                  {[
                    inReview > 0 && `${inReview} in review`,
                    dropped > 0 && `${dropped} skipped`,
                    cancelledGates > 0 && `${cancelledGates} gate${cancelledGates === 1 ? "" : "s"} cancelled`,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </p>
              )}
            </>
          )}
        </div>
        <div className="rounded-lg border border-border bg-card p-4">
          <p className="text-xs text-muted-foreground">Cost</p>
          <p className="mt-1 font-mono text-sm font-medium" title={task.cost ? costCaveats(task.cost).join(", ") : undefined}>
            {task.cost ? formatUsd(task.cost.cost_usd) : "–"}
          </p>
          {task.cost && (
            <p className="mt-0.5 text-xs text-muted-foreground">
              {task.cost.runs} run{task.cost.runs === 1 ? "" : "s"}
              {costBasis(task.cost) && ` · ${costBasis(task.cost)}`}
            </p>
          )}
          {task.cost && task.task_budget_usd != null && (
            <TaskSpendMeter spent={task.cost.cost_usd} cap={task.task_budget_usd} />
          )}
        </div>
      </div>

      <TaskProgress task={task} />

      {isEmployeeTask && (
        <EmployeeExecutionSummary
          task={task}
          liveWorkers={liveWorkers}
          liveWorkersLoaded={liveWorkersLoaded}
          liveWorkersError={liveWorkersError}
          taskRuns={taskRuns}
          isActive={isActive}
          onOpenRunTree={onOpenRunTree}
          onRetryLiveWorkers={onRetryLiveWorkers}
        />
      )}

      <TaskProcessRecord task={task} />

      <TaskMetricsCard
        taskId={task.task_id}
        status={task.status}
        active={isActive}
        revision={`${task.status}|${task.cost?.runs ?? 0}|${steps.map((s) => `${s.status}${s.retries}`).join(",")}`}
      />

      {task.cost && task.cost.runs > 0 && <TaskCostBreakdown cost={task.cost} />}

      <TaskWorkspaceCard task={task} />

      <TaskConfigSection task={task} />

      {task.agents && <TaskAgentsSummary agents={task.agents} onOpen={onOpenAgents} />}

      <TaskRoles task={task} onEdited={onRoleEdited} />

      {task.advisor && (
        <section aria-labelledby="task-advisor-title">
          <h3 id="task-advisor-title" className="mb-1 text-sm font-semibold">Advisor</h3>
          <p className="text-xs text-muted-foreground">{task.advisor.summary}</p>
          <StepConsults title="While planning" consults={task.advisor.consults.filter((c) => !c.step_id)} />
        </section>
      )}

      {steps.length > 0 && (
        <div>
          <h3 className="text-sm font-semibold mb-2">Steps</h3>
          <div className="rounded-lg border border-border bg-card divide-y divide-border">
            {steps.map((step: TaskStep) => (
              <div key={step.id} id={stepAnchor(step.id)} tabIndex={-1} className="px-4 py-3 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring">
                <div className="flex items-start gap-3">
                  {stepIcon(step)}
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                      <span className="text-xs text-muted-foreground">#{step.step_index + 1}</span>
                      {step.kind === "gate" && <span className="font-mono text-xs text-muted-foreground">gate {step.step_key}</span>}
                      {step.kind === "wait" && <span className="font-mono text-xs text-muted-foreground">wait {step.step_key}</span>}
                      {stepBadge(step)}
                      {step.worker_id && (
                        <a
                          href={historyHref(step.worker_id, task.task_id)}
                          className="text-xs text-muted-foreground underline decoration-dotted underline-offset-2 hover:text-foreground"
                          title="打开该 Worker 的运行详情（启动命令、输入 prompt、stream-json 事件）"
                        >
                          {step.worker_id}
                        </a>
                      )}
                      {stepRoles(step) && <span className="font-mono text-xs text-muted-foreground">{stepRoles(step)}</span>}
                      <StepSpan step={step} active={isActive} />
                      <WorktreeMarker workspaces={worktrees.get(step.id)} />
                      {unfinished.has(step.id) && <CheckpointUnfinished />}
                      {step.status === "completed" && step.review_stage && (
                        <span className="text-xs text-muted-foreground">
                          Waiting for{" "}
                          {reviewingRole(step) ? `review: ${reviewingRole(step)?.role}` : "the built-in review"}
                        </span>
                      )}
                    </div>
                    <p className="mt-1 text-sm">{step.instruction}</p>
                    <StepConsults consults={(task.advisor?.consults ?? []).filter((c) => c.step_id === step.id)} />
                    {step.target_files && step.target_files.length > 0 && (
                      <div className="mt-1.5 flex flex-wrap gap-1">
                        {step.target_files.map((f) => (
                          <span
                            key={f}
                            className="inline-flex items-center gap-1 rounded bg-muted px-1.5 py-0.5 text-xs text-muted-foreground"
                          >
                            <FileCode className="h-3 w-3" />
                            {f}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      <TaskWorkspaces task={task} onChanged={onContinued} />

      {task.status === "completed" && task.project_id && (
        <LessonsDraftNote taskId={task.task_id} projectId={task.project_id} />
      )}

      <TaskFindings entries={task.journal || []} />

      <LiveActivityFeed taskId={task.task_id} isActive={isActive} />
    </div>
  );
}

// --- Progress: the Planner's notes, and the task's final summary or closing note ---

const NOTE_FIELDS: [keyof Omit<ProgressNote, "at">, string][] = [
  ["done", "Done"],
  ["now", "Now"],
  ["next", "Next"],
  ["risks", "Risks"],
  ["estimate", "Estimate"],
];

function NoteFields({ note }: { note: ProgressNote }) {
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
      {NOTE_FIELDS.map(([field, label]) => (
        <div key={field} className="contents">
          <dt className="text-muted-foreground">{label}</dt>
          <dd className="min-w-0 whitespace-pre-wrap break-words">{note[field]}</dd>
        </div>
      ))}
    </dl>
  );
}

// How an ended task's last word is shown: a completed task's final summary (its result), a failed one's closing
// note (its error), a stopped one's closing note (its result).
const ENDINGS: Record<string, { title: string; Icon: typeof CheckCircle2; box: string; label: string }> = {
  completed: { title: "Final summary", Icon: CheckCircle2, box: "border-success/30 bg-success/5", label: "text-muted-foreground" },
  failed: { title: "Closing note", Icon: AlertCircle, box: "border-destructive/30 bg-destructive/5", label: "text-destructive" },
  stopped: { title: "Closing note", Icon: Pause, box: "border-border bg-card", label: "text-muted-foreground" },
};

/**
 * Where the task stands: once it has ended, its final summary (completed) or closing note (failed, stopped) on top;
 * then the Planner's latest progress note, and the earlier ones below it. Nothing while there is neither.
 */
function TaskProgress({ task }: { task: TaskDetail }) {
  const { tx } = useLocale();
  const notes = task.progress ?? [];
  const ending = ENDINGS[task.status];
  const endingText = ending && (task.status === "failed" ? task.error : task.result_summary);
  const fullResult = fullResultMarkdown(task);
  const fileNotice = fileDeliveryDegradationText(task.delivery);
  if (!endingText && notes.length === 0) return null;
  const [latest, ...earlier] = notes;
  return (
    <section aria-labelledby="task-progress-title">
      <h3 id="task-progress-title" className="mb-2 text-sm font-semibold">
        Progress
      </h3>
      <div className="space-y-3">
        {ending && endingText && (
          <div className={cn("rounded-lg border px-4 py-3", ending.box)}>
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
              <p className={cn("flex items-center gap-1.5 text-xs font-medium", ending.label)}>
                <ending.Icon className="h-3.5 w-3.5" />
                {ending.title}
              </p>
              {fullResult && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  className="pointer-coarse:min-h-11"
                  onClick={() => downloadResultMarkdown(task)}
                >
                  <Download className="mr-1.5 h-3.5 w-3.5" />
                  下载完整结果 (.md)
                </Button>
              )}
            </div>
            {fileNotice && (
              <p role="status" data-testid="file-delivery-degradation" className="mb-2 text-xs text-warning">
                {fileNotice}
              </p>
            )}
            {/* One heading per field, kept below the section's own heading. */}
            <div className="[&_h2]:mb-1 [&_h2]:mt-4 [&_h2]:text-sm [&_h2]:font-semibold">
              <Markdown>{endingText}</Markdown>
            </div>
          </div>
        )}
        {latest && (
          <div className="rounded-lg border border-border bg-card px-4 py-3">
            <p className="mb-2 text-xs text-muted-foreground">
              {task.coordinator_mode === "employee"
                ? tx("Bot 协调器最新进展", "Latest note from the Coordinator")
                : "Latest note from the Planner"}{" "}
              · {formatTime(latest.at)}
            </p>
            <NoteFields note={latest} />
          </div>
        )}
        {earlier.length > 0 && (
          <details className="rounded-lg border border-border bg-card">
            <summary className="cursor-pointer px-4 py-2 text-xs text-muted-foreground">
              Earlier notes ({earlier.length})
            </summary>
            <ol className="divide-y divide-border border-t border-border">
              {earlier.map((note) => (
                <li key={note.at} className="px-4 py-3">
                  <p className="mb-1.5 text-xs text-muted-foreground">{formatTime(note.at)}</p>
                  <NoteFields note={note} />
                </li>
              ))}
            </ol>
          </details>
        )}
      </div>
    </section>
  );
}

function TaskProcessRecord({ task }: { task: TaskDetail }) {
  const record = task.process_record;
  if (!record) return null;
  return (
    <section aria-labelledby="task-process-record-title">
      <h3 id="task-process-record-title" className="mb-2 text-sm font-semibold">Process record</h3>
      <div className="space-y-4 rounded-lg border border-border bg-card px-4 py-3 text-sm">
        {(["Roles", "Reviews", "Verification", "Escalations", "Runs"] as const)
          .filter((name) => name !== "Runs" || (record.sections.Runs?.length ?? 0) > 0).map((name) => (
          <div key={name}>
            <h4 className="mb-1 text-xs font-medium text-muted-foreground">{name}</h4>
            <ul className="space-y-1">
              {(record.sections[name] ?? []).map((entry, index) => (
                <li key={index} className="whitespace-pre-wrap break-words">{entry}</li>
              ))}
            </ul>
          </div>
        ))}
        <p className="break-words text-xs text-muted-foreground">{record.remote_safety}</p>
        {record.omitted > 0 && <p className="text-xs text-muted-foreground">{record.omitted} records omitted.</p>}
      </div>
    </section>
  );
}

// --- Lessons: the draft a completed task left for review ---

/** When the task's lessons wait as a draft (the project's distill_lessons "draft"), a link to review it. */
function LessonsDraftNote({ taskId, projectId }: { taskId: string; projectId: string }) {
  const [draft, setDraft] = useState<KnowledgeDraft | null>(null);
  useEffect(() => {
    let alive = true;
    fetchKnowledgeDrafts(projectId)
      .then(({ drafts }) => alive && setDraft(drafts.find((d) => d.task_id === taskId) ?? null))
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [taskId, projectId]);
  if (!draft) return null;
  return (
    <p className="rounded-lg border border-border bg-card px-4 py-3 text-sm">
      This task&apos;s lessons are a draft that agents do not see yet: <span className="font-medium">{draft.title}</span>.{" "}
      <a
        href={`#projects/${encodeURIComponent(projectId)}/knowledge/${encodeURIComponent(draft.draft_id)}`}
        className="font-medium text-primary underline-offset-2 hover:underline"
      >
        Review the draft
      </a>
    </p>
  );
}

// --- Roles: the roles the task's Planner defined for its steps ---

/** The roles a step runs and is reviewed as, e.g. "as tester v2 + review: security, docs (advisory)"; "" for the
 * built-in ones. */
function stepRoles(step: TaskStep, versions = true) {
  const version = (v: number | null) => (versions && v != null ? ` v${v}` : "");
  const reviews = (step.review_roles ?? []).map(
    (item) => `${item.role}${version(item.version)}${item.required ? "" : " (advisory)"}`,
  );
  return [
    step.role_key && `as ${step.role_key}${version(step.role_version)}`,
    reviews.length > 0 && `+ review: ${reviews.join(", ")}`,
  ].filter(Boolean).join(" ");
}

const ROLE_TEXT = "mt-1 max-h-64 overflow-y-auto whitespace-pre-wrap break-words rounded-md bg-muted px-3 py-2 font-mono text-xs";

/** Who wrote a version, and the template it was copied from. */
function versionSource(v: { via: PlannerRole["via"]; template: string | null }) {
  return [v.via === "user" && "by you", v.template && `from template ${v.template}`].filter(Boolean).join(", ");
}

/** A role's line (kind, version, profile, the steps that name it, its numbers), opening on its prompt, harness and
 * versions, and, while the task has not completed, the user's edit. */
function RoleRow({ role, task, onEdited }: { role: PlannerRole; task: TaskDetail; onEdited: () => void }) {
  return (
    <li>
      <details className="group">
        <summary className="flex min-h-11 cursor-pointer list-none items-start gap-2 px-4 py-3 hover:bg-accent/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring [&::-webkit-details-marker]:hidden">
          <ChevronDown
            aria-hidden="true"
            className="mt-0.5 h-4 w-4 shrink-0 -rotate-90 text-muted-foreground transition-transform duration-150 group-open:rotate-0 motion-reduce:transition-none"
          />
          <span className="min-w-0 flex-1 space-y-1">
            <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="break-all font-mono text-sm font-semibold">{role.id}</span>
              <Badge variant="outline">{role.kind === "work" ? "Work" : "Review"}</Badge>
              <span className="font-mono text-xs text-muted-foreground">v{role.version}</span>
              {role.via === "user" && (
                <Badge variant="default" title="You wrote its current version: the Planner cannot change it">
                  edited by you
                </Badge>
              )}
              <RoleProfile role={role} />
            </span>
            <span className="block text-xs">
              <span className="text-muted-foreground">Steps</span>{" "}
              {role.steps.length ? <span className="font-mono">{role.steps.join(", ")}</span> : "none yet"}
            </span>
            <RoleStatsLine stats={role.stats} />
          </span>
        </summary>
        <div className="space-y-3 border-t border-border py-3 pl-10 pr-4 text-xs">
          {task.agents?.editable && (
            <TaskRoleEditor taskId={task.task_id} projectId={task.project_id ?? null} role={role} onSaved={onEdited} />
          )}
          <div>
            <p className="font-medium text-muted-foreground">Role prompt</p>
            <pre className={ROLE_TEXT}>{role.role_prompt}</pre>
          </div>
          <div>
            <p className="font-medium text-muted-foreground">Harness</p>
            {role.harness ? (
              <pre className={ROLE_TEXT}>{role.harness}</pre>
            ) : (
              <p className="mt-1">None of its own: the working style that applies.</p>
            )}
          </div>
          {role.items.length > 0 && (
            <div>
              <p className="font-medium text-muted-foreground">Items</p>
              <p className="mt-1">
                {role.items.map((item) => (item.name ? `${item.name} (${item.kind})` : item.id)).join(", ")}
              </p>
            </div>
          )}
          <div>
            <p className="font-medium text-muted-foreground">Versions and reasons</p>
            <ol className="mt-1 space-y-1">
              {[...role.versions].reverse().map((v) => (
                <li key={v.version} className="whitespace-pre-wrap break-words">
                  <span className="font-mono">v{v.version}</span>
                  <span className="text-muted-foreground"> · {formatTime(v.created_at)}</span>
                  {versionSource(v) && <span className="text-muted-foreground"> · {versionSource(v)}</span>}
                  {v.reason && ` · ${v.reason}`}
                </li>
              ))}
            </ol>
          </div>
        </div>
      </details>
    </li>
  );
}

/** The roles the task's Planner defined, then the built-in Worker's and Reviewer's numbers to compare them with;
 * nothing while it defined none. */
function TaskRoles({ task, onEdited }: { task: TaskDetail; onEdited: () => void }) {
  if (!task.roles?.length) return null;
  const builtin = task.builtin_role_stats;
  const builtinRows: [string, string, RoleStats][] = builtin
    ? [
        ["Built-in Worker", "the steps no work role runs", builtin.worker],
        ["Built-in Reviewer", "every reviewed step", builtin.reviewer],
      ]
    : [];
  return (
    <section aria-labelledby="task-roles-title">
      <h3 id="task-roles-title" className="mb-2 text-sm font-semibold">
        Roles
      </h3>
      <ul className="divide-y divide-border rounded-lg border border-border bg-card">
        {task.roles.map((role) => (
          <RoleRow key={role.id} role={role} task={task} onEdited={onEdited} />
        ))}
        {builtinRows.map(([name, detail, stats]) => (
          <li key={name} className="space-y-1 py-3 pl-10 pr-4">
            <p className="text-xs">
              <span className="text-sm font-semibold">{name}</span>
              <span className="text-muted-foreground"> · for comparison: {detail}</span>
            </p>
            <RoleStatsLine stats={stats} />
          </li>
        ))}
      </ul>
    </section>
  );
}

// --- Findings: the task journal ---

type BadgeVariant = "default" | "success" | "warning" | "destructive" | "outline";

const JOURNAL_KINDS: Record<JournalEntry["kind"], { label: string; variant: BadgeVariant }> = {
  failure_hold: { label: "失败处理", variant: "warning" },
  step_accepted: { label: "Accepted", variant: "success" },
  step_failed: { label: "Failed", variant: "destructive" },
  step_retry: { label: "Retry", variant: "warning" },
  decision: { label: "Decision", variant: "default" },
  supplement: { label: "Supplement", variant: "default" },
  session_switch: { label: "New session", variant: "outline" },
  handoff: { label: "Handoff", variant: "outline" },
  progress: { label: "Progress", variant: "outline" },
  profile_choice: { label: "Profile choice", variant: "outline" },
  concurrency_change: { label: "Concurrency", variant: "outline" },
  role_defined: { label: "Role", variant: "outline" },
  gate_opened: { label: "Gate opened", variant: "warning" },
  gate_updated: { label: "Gate updated", variant: "outline" },
  gate_cancelled: { label: "Gate cancelled", variant: "outline" },
  gate_closed: { label: "Gate passed", variant: "success" },
};

/** The task journal, newest first: steps accepted, failed or retried with what their Worker and Reviewer
 * learned, the Planner's decisions, its choices of profile and concurrency and the roles it defines, the
 * supplements, and new Planner sessions with their handoffs. */
function TaskFindings({ entries: all }: { entries: JournalEntry[] }) {
  // The progress notes have a section of their own (TaskProgress).
  const entries = all.filter((entry) => entry.kind !== "progress");
  if (entries.length === 0) return null;
  return (
    <div>
      <h3 className="text-sm font-semibold mb-2">Findings</h3>
      <ol className="rounded-lg border border-border bg-card divide-y divide-border">
        {[...entries].reverse().map((entry) => {
          const kind = JOURNAL_KINDS[entry.kind] ?? { label: entry.kind, variant: "outline" as const };
          return (
            <li key={entry.id} className="px-4 py-3">
              <div className="flex flex-wrap items-baseline gap-2">
                <Badge variant={kind.variant}>{kind.label}</Badge>
                {(entry.step_key || entry.step_id) && (
                  <span className="font-mono text-xs text-muted-foreground">{entry.step_key || entry.step_id}</span>
                )}
                <span className="text-xs text-muted-foreground">{formatTime(entry.created_at)}</span>
              </div>
              <ClampedText text={entry.summary || "(no summary)"} className="mt-1 text-sm" />
              {entry.learnings.length > 0 && (
                <ul className="mt-1.5 list-disc space-y-0.5 pl-5 text-sm text-muted-foreground">
                  {entry.learnings.map((learning, i) => (
                    <li key={i}>{learning}</li>
                  ))}
                </ul>
              )}
            </li>
          );
        })}
      </ol>
    </div>
  );
}

// --- Sessions Tab ---

function EarlierLine() {
  return (
    <p className="flex items-center justify-center gap-1.5 py-1 text-xs text-muted-foreground">
      <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
      loading earlier…
    </p>
  );
}

export function SessionsTab({ taskId, status, generation = 0 }: { taskId: string; status: TaskDetail["status"]; generation?: number }) {
  const [live, setLive] = useState(true);
  const { events, loadingEarlier, latestSeq, scrollRef, onScroll, append } = useEventWindow(
    taskId,
    (before, signal) => fetchTaskActivityWindow(taskId, before, signal),
  );

  // A terminal stream ends with done; subscribe again when the task resumes.
  useEffect(() => {
    if (latestSeq === null) return;
    let stopped = false;
    setLive(true);
    const stop = streamTaskActivity(taskId, latestSeq, append, () => {
      if (!stopped) setLive(false);
    });
    return () => { stopped = true; stop(); };
  }, [taskId, status, generation, latestSeq, append]);

  const grouped = new Map<string, ActivityEvent[]>();
  for (const ev of events) {
    const key = ev.worker || "system";
    if (!grouped.has(key)) grouped.set(key, []);
    grouped.get(key)!.push(ev);
  }

  return (
    <div className="flex h-full flex-col">
      <div className="flex items-center gap-2 border-b border-border px-4 py-2">
        <span className="text-xs text-muted-foreground">
          {events.length} events
        </span>
        {live && (
          <span className="flex items-center gap-1 text-xs text-success">
            <span className="relative flex h-1.5 w-1.5">
              <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-success opacity-75" />
              <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-success" />
            </span>
            Live
          </span>
        )}
      </div>
      <div ref={scrollRef} onScroll={onScroll} className="flex-1 overflow-y-auto p-4 space-y-1.5">
        {loadingEarlier && <EarlierLine />}
        {events.length === 0 && (
          <div className="flex h-full items-center justify-center">
            <p className="text-sm text-muted-foreground">No activity yet</p>
          </div>
        )}
        {events.map((ev) => (
          <div
            key={ev.seq}
            className={cn(
              "flex items-start gap-2 rounded px-3 py-2 text-sm",
              ev.kind === "error" ? "bg-destructive/10" : "hover:bg-muted/50",
            )}
          >
            {activityKindIcon(ev.kind)}
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2">
                <span className="text-xs font-medium text-muted-foreground">
                  {ev.worker || "system"}
                </span>
                <span className="text-xs text-muted-foreground/60">
                  {formatTime(ev.created_at)}
                </span>
              </div>
              <p className={cn(
                "mt-0.5 whitespace-pre-wrap break-all",
                ev.kind === "error" && "text-destructive",
              )}>
                {ev.summary || ev.kind}
              </p>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

// --- Conversation Tab ---

interface EmployeeConversationRow {
  key: string;
  role: "user" | "assistant";
  content: string;
  createdAt: string;
}

function EmployeeConversationTab({ taskId, managerId }: { taskId: string; managerId?: string | null }) {
  const { tx } = useLocale();
  const [chatRows, setChatRows] = useState<EmployeeConversationRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [reloadTick, setReloadTick] = useState(0);
  const sessionId = `task-chat:${taskId}`;

  useEffect(() => {
    const ctrl = new AbortController();
    let alive = true;
    setChatRows([]);
    setLoading(true);
    setLoadError("");
    fetchChatHistory(sessionId, {
      limit: 100,
      signal: ctrl.signal,
      ...(managerId ? { managerId } : {}),
    })
      .then((page) => {
        if (!alive || ctrl.signal.aborted) return;
        const rows: EmployeeConversationRow[] = page.messages
          .filter((m: DbChatMessage) => (m.role === "user" || m.role === "assistant") && typeof m.content === "string" && m.content.trim().length > 0)
          .map((m: DbChatMessage) => ({
            key: m.message_id,
            role: m.role === "user" ? "user" : "assistant",
            content: m.content,
            createdAt: m.created_at,
          }));
        setChatRows((prev) => {
          if (prev.length === 0) return rows;
          const byKey = new Map<string, EmployeeConversationRow>();
          for (const row of rows) byKey.set(row.key, row);
          for (const row of prev) {
            if (!byKey.has(row.key)) byKey.set(row.key, row);
          }
          return Array.from(byKey.values());
        });
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (!alive || ctrl.signal.aborted) return;
        setLoading(false);
        setLoadError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      alive = false;
      ctrl.abort();
    };
  }, [sessionId, managerId, reloadTick]);

  useEffect(() => {
    let alive = true;
    const stop = watchChat(
      sessionId,
      (msg) => {
        if (!alive) return;
        const msgId = typeof msg.message_id === "string" ? msg.message_id : "";
        const role = msg.role === "user" || msg.role === "assistant" ? msg.role : null;
        const content = typeof msg.content === "string" ? msg.content : "";
        if (!msgId || !role || !content.trim()) return;
        const incomingCreatedAt = typeof msg.created_at === "string" && msg.created_at ? msg.created_at : null;
        setChatRows((prev) => {
          const idx = prev.findIndex((r) => r.key === msgId);
          if (idx >= 0) {
            const next = [...prev];
            next[idx] = {
              ...next[idx],
              role,
              content,
              createdAt: incomingCreatedAt ?? next[idx].createdAt,
            };
            return next;
          }
          return [
            ...prev,
            {
              key: msgId,
              role,
              content,
              createdAt: incomingCreatedAt ?? new Date().toISOString(),
            },
          ];
        });
      },
      managerId ?? undefined,
    );
    return () => {
      alive = false;
      stop();
    };
  }, [sessionId, managerId]);

  if (!loading && !loadError && chatRows.length === 0) {
    return <EmployeeLegacyFallbackConversation taskId={taskId} />;
  }

  return (
    <div className="h-full overflow-y-auto p-5 space-y-3">
      {loading && chatRows.length === 0 && (
        <div className="flex h-48 items-center justify-center gap-2 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 motion-safe:animate-spin" aria-hidden="true" />
          <span>{tx("正在加载对话记录…", "Loading conversation…")}</span>
        </div>
      )}
      {!loading && loadError && chatRows.length === 0 && (
        <div
          role="alert"
          className="flex items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"
        >
          <span className="min-w-0 break-words">
            {tx("加载对话失败：", "Failed to load conversation: ")}
            {loadError}
          </span>
          <button
            type="button"
            onClick={() => setReloadTick((n) => n + 1)}
            className="shrink-0 rounded border border-destructive/40 px-2.5 py-1 text-xs font-medium text-destructive hover:bg-destructive/10 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
          >
            {tx("重试", "Retry")}
          </button>
        </div>
      )}
      {chatRows.map((msg) => {
        const isUser = msg.role === "user";
        return (
          <div
            key={msg.key}
            className={cn("flex gap-3", isUser ? "justify-end" : "justify-start")}
          >
            {!isUser && (
              <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-primary/10">
                <Bot className="h-3.5 w-3.5 text-primary" />
              </div>
            )}
            <div
              className={cn(
                "max-w-[75%] rounded-lg px-4 py-2.5 text-sm",
                isUser
                  ? "bg-primary text-primary-foreground"
                  : "bg-muted text-foreground",
              )}
            >
              {isUser ? (
                <p className="whitespace-pre-wrap break-words">{msg.content}</p>
              ) : (
                <Markdown>{msg.content}</Markdown>
              )}
              <p className="mt-1 text-xs opacity-60">{formatTime(msg.createdAt)}</p>
            </div>
            {isUser && (
              <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-accent">
                <User className="h-3.5 w-3.5 text-muted-foreground" />
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

function EmployeeLegacyFallbackConversation({ taskId }: { taskId: string }) {
  const { tx } = useLocale();
  const { events: legacyEvents, loadingEarlier, scrollRef, onScroll } = useEventWindow(
    taskId,
    (before, signal) => fetchTaskConversation(taskId, before, signal),
  );

  return (
    <div ref={scrollRef} onScroll={onScroll} className="h-full overflow-y-auto p-5 space-y-3">
      {loadingEarlier && <EarlierLine />}
      {legacyEvents.length === 0 && (
        <div className="flex h-48 flex-col items-center justify-center gap-2 text-center">
          <p className="text-sm text-muted-foreground">
            {tx("暂无对话记录", "No conversation for this task yet")}
          </p>
          <a
            href={`#work/task/${encodeURIComponent(taskId)}`}
            className="inline-flex items-center rounded-md px-2 py-1 text-xs text-primary hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
          >
            {tx("前往工作台与 Bot 对话", "Open in Work to talk with the Bot")}
          </a>
        </div>
      )}
      {legacyEvents.map((msg) => {
        const isUser = msg.kind === "user_message";
        return (
          <div
            key={msg.seq}
            className={cn("flex gap-3", isUser ? "justify-end" : "justify-start")}
          >
            {!isUser && (
              <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-primary/10">
                <Bot className="h-3.5 w-3.5 text-primary" />
              </div>
            )}
            <div
              className={cn(
                "max-w-[70%] rounded-lg px-4 py-2.5 text-sm",
                isUser
                  ? "bg-primary text-primary-foreground"
                  : "bg-muted text-foreground",
              )}
            >
              <p className="whitespace-pre-wrap">{msg.summary || ""}</p>
              <p className="mt-1 text-xs opacity-60">{formatTime(msg.created_at)}</p>
            </div>
            {isUser && (
              <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-accent">
                <User className="h-3.5 w-3.5 text-muted-foreground" />
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

export function ConversationTab({
  taskId,
  isEmployeeTask = false,
  managerId,
}: {
  taskId: string;
  isEmployeeTask?: boolean;
  managerId?: string | null;
}) {
  if (isEmployeeTask) {
    return <EmployeeConversationTab taskId={taskId} managerId={managerId} />;
  }
  return <PlannerConversationTab taskId={taskId} />;
}

function PlannerConversationTab({ taskId }: { taskId: string }) {
  const { events: messages, loadingEarlier, scrollRef, onScroll } = useEventWindow(
    taskId,
    (before, signal) => fetchTaskConversation(taskId, before, signal),
  );

  return (
    <div ref={scrollRef} onScroll={onScroll} className="h-full overflow-y-auto p-5 space-y-3">
      {loadingEarlier && <EarlierLine />}
      {messages.length === 0 && (
        <div className="flex h-48 items-center justify-center">
          <p className="text-sm text-muted-foreground">No conversation for this task</p>
        </div>
      )}
      {messages.map((msg) => {
        const isUser = msg.kind === "user_message";
        return (
          <div
            key={msg.seq}
            className={cn("flex gap-3", isUser ? "justify-end" : "justify-start")}
          >
            {!isUser && (
              <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-primary/10">
                <Bot className="h-3.5 w-3.5 text-primary" />
              </div>
            )}
            <div
              className={cn(
                "max-w-[70%] rounded-lg px-4 py-2.5 text-sm",
                isUser
                  ? "bg-primary text-primary-foreground"
                  : "bg-muted text-foreground",
              )}
            >
              <p className="whitespace-pre-wrap">{msg.summary || ""}</p>
              <p className="mt-1 text-xs opacity-60">{formatTime(msg.created_at)}</p>
            </div>
            {isUser && (
              <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-accent">
                <User className="h-3.5 w-3.5 text-muted-foreground" />
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

// --- Pipeline DAG Tab ---

/** How a node of the pipeline shows a status: a word (color is never the only signal) and a look built from the
 * theme's tokens. */
interface NodeLook {
  label: string;
  border: string;
  borderStyle: "solid" | "dashed";
  background: string;
  color: string;
  muted?: boolean;
}

const tint = (token: string, percent: number) => `color-mix(in srgb, var(${token}) ${percent}%, var(--color-card))`;

/** One look per step status (task_steps.status); "completed" is a step awaiting its review. */
const STEP_LOOKS: Record<string, NodeLook> = {
  pending: { label: "Not started", border: "var(--color-border)", borderStyle: "solid", background: "var(--color-card)",
             color: "var(--color-muted-foreground)" },
  dispatched: { label: "Running", border: "var(--color-primary)", borderStyle: "solid",
                background: tint("--color-primary", 16), color: "var(--color-foreground)" },
  deciding: { label: "Awaiting decision", border: "var(--color-warning)", borderStyle: "solid",
              background: tint("--color-warning", 12), color: "var(--color-foreground)" },
  consulting: { label: "请教中", border: "var(--color-primary)", borderStyle: "solid",
                background: tint("--color-primary", 10), color: "var(--color-foreground)" },
  completed: { label: "In review", border: "var(--color-primary)", borderStyle: "dashed",
               background: tint("--color-primary", 8), color: "var(--color-foreground)" },
  verified: { label: "Done", border: "var(--color-success)", borderStyle: "solid",
              background: tint("--color-success", 12), color: "var(--color-foreground)" },
  failed: { label: "Failed", border: "var(--color-destructive)", borderStyle: "solid",
            background: tint("--color-destructive", 12), color: "var(--color-foreground)" },
  skipped: { label: "Skipped", border: "var(--color-muted-foreground)", borderStyle: "dashed",
             background: "var(--color-background)", color: "var(--color-muted-foreground)", muted: true },
};

function stepLook(status: string): NodeLook {
  return STEP_LOOKS[status] ?? { ...STEP_LOOKS.pending, label: status };
}

function waitLook(step: TaskStep, wait?: TaskWait): NodeLook {
  const state = wait?.state ?? "pending";
  const status = { pending: "pending", waiting: "pending", ready: "verified", done: "verified",
    timed_out: "deciding", cancel_requested: "pending", failed: "failed", skipped: "skipped" }[state];
  return { ...stepLook(wait ? status : step.status), label: WAIT_STATES[state].label };
}

/** One look per gate state, in the steps' tokens; the gate's shape (a hexagon with a pause icon) sets it apart. */
const GATE_LOOKS: Record<GateState, NodeLook> = {
  pending: { ...STEP_LOOKS.pending, label: GATE_STATES.pending.label },
  open: { label: GATE_STATES.open.label, border: "var(--color-warning)", borderStyle: "solid",
          background: tint("--color-warning", 14), color: "var(--color-foreground)" },
  discussing: { ...STEP_LOOKS.dispatched, label: GATE_STATES.discussing.label },
  passed: { ...STEP_LOOKS.verified, label: GATE_STATES.passed.label },
  cancelled: { label: GATE_STATES.cancelled.label, border: "var(--color-muted-foreground)", borderStyle: "dashed",
               background: "var(--color-background)", color: "var(--color-muted-foreground)" },
  skipped: { ...STEP_LOOKS.skipped, label: GATE_STATES.skipped.label },
};

/** A discussing gate's look by whose turn it is (`gateTurn`): the user's like an open gate, the Planner's like a
 * running step. */
const GATE_TURN_LOOKS: Record<keyof typeof GATE_TURNS, NodeLook> = {
  user: { ...GATE_LOOKS.open, label: GATE_TURNS.user.label },
  planner: { ...STEP_LOOKS.dispatched, label: GATE_TURNS.planner.label },
};

/** A gate step's state: its gate's, else what its step status says. */
function gateState(step: TaskStep, gate: UserGate | undefined): GateState {
  if (gate) return gate.state;
  if (step.status === "waiting_user") return "open";
  if (step.status === "verified") return "passed";
  return step.status === "skipped" ? "skipped" : "pending";
}

/** The Planner's and the result node's look, from the task's status. */
function taskLook(status: string, live: string): NodeLook {
  if (status === "waiting") return { ...STEP_LOOKS.pending, label: "Waiting" };
  if (status === "completed") return { ...STEP_LOOKS.verified, label: "Completed" };
  if (status === "failed") return { ...STEP_LOOKS.failed, label: "Failed" };
  const quiet: Record<string, string> = { stopped: "Stopped", cancelled: "Cancelled", pending: "Starting",
                                         [READY_STATUS]: READY_LABEL };
  return status in quiet ? { ...STEP_LOOKS.pending, label: quiet[status] } : { ...STEP_LOOKS.dispatched, label: live };
}

/** Why each dropped step was dropped, from the journal: the decision that dropped it (a replan names the steps it
 * dropped or stopped; a decided step that a replan dropped has an entry of its own). */
function droppedBecause(journal: JournalEntry[], steps: TaskStep[]): Map<string, string> {
  const byKey = new Map(steps.filter((s) => s.status === "skipped" && s.step_key).map((s) => [s.step_key, s.id]));
  const why = new Map<string, string>();
  for (const entry of journal) {
    if (entry.kind !== "decision") continue;
    if (entry.step_id && entry.summary.includes("The step was dropped")) why.set(entry.step_id, entry.summary);
    for (const match of entry.summary.matchAll(/(?:dropped|stopped) ([\w.-]+(?:, [\w.-]+)*)/g)) {
      for (const name of match[1].split(", ")) {
        const id = byKey.get(name.replace(/\.$/, ""));
        if (id && !why.has(id)) why.set(id, entry.summary);
      }
    }
  }
  return why;
}

// xyflow's dark mode, in the theme's tokens.
const PIPELINE_THEME = {
  "--xy-background-color": "var(--color-background)",
  "--xy-controls-button-background-color": "var(--color-muted)",
  "--xy-controls-button-background-color-hover": "var(--color-accent)",
  "--xy-controls-button-color": "var(--color-foreground)",
  "--xy-controls-button-border-color": "var(--color-border)",
} as CSSProperties;

const NODE_W = 180;
const NODE_H = 60;
const GAP_X = 36;
const ROW_H = 110;
/** A consult's node: small and dashed, `CONSULT_GAP` beside what it hangs on (its step, the Planner, or the consult
 * before it), tied to it by a dashed line of its own: no dependency edge. It sits level with the top of its step,
 * clear of the middle of the row, where an edge that skips a row runs across. */
const CONSULT_W = 116;
const CONSULT_H = 22;
const CONSULT_TOP = 4;
const CONSULT_GAP = 14;
const CONSULT_SLOT = CONSULT_W + CONSULT_GAP;

/** A consult's look by its state: going, answered, or ended without an answer (its label says which). */
const CONSULT_LOOKS: Record<ConsultTone, NodeLook> = {
  live: { label: "", border: "var(--color-primary)", borderStyle: "dashed", background: tint("--color-primary", 14),
          color: "var(--color-foreground)" },
  answered: { label: "", border: "var(--color-success)", borderStyle: "dashed", background: tint("--color-success", 12),
              color: "var(--color-foreground)" },
  failed: { label: "", border: "var(--color-destructive)", borderStyle: "dashed",
            background: tint("--color-destructive", 12), color: "var(--color-foreground)" },
};

function nodeStyle(look: NodeLook) {
  return {
    width: NODE_W, height: NODE_H, padding: 0, borderRadius: 12,
    background: look.background, color: look.color,
    border: `2px ${look.borderStyle} ${look.border}`,
    opacity: look.muted ? 0.8 : 1,
    // React Flow leaves a node that is neither selectable nor draggable without pointer events; its card needs them.
    pointerEvents: "all" as const,
  };
}

/** Nodes that name their card (`NodeCards`) for assistive technology, where focus lands: on the node, or on a gate's
 * button (`GateNode`). */
const described = (nodes: Node[]): Node[] =>
  nodes.map((node) => ((node.type === "gate" || node.type === "condition") ? node : { ...node, domAttributes: { "aria-details": nodeCardId(node.id) } }));

function NodeLabel({
  name,
  look,
  note,
  role,
  detail,
}: {
  name: string;
  look: NodeLook;
  note?: string;
  /** The roles a step runs and is reviewed as. */
  role?: string;
  /** A line of what the step does, shown when there is no role line (the node fits one of the two). */
  detail?: string;
}) {
  return (
    <div className="flex h-full w-full flex-col items-center justify-center overflow-hidden px-2 leading-tight">
      <span className={cn("max-w-full truncate font-mono text-xs font-semibold", look.muted && "line-through")}>{name}</span>
      {role ? (
        <span className="mt-0.5 max-w-full truncate font-mono text-xs">{role}</span>
      ) : (
        detail && <span className="mt-0.5 max-w-full truncate text-xs opacity-80">{detail}</span>
      )}
      <span className="mt-1 max-w-full truncate text-xs">{look.label}{note ? ` · ${note}` : ""}</span>
    </div>
  );
}

interface GateNodeData extends Record<string, unknown> {
  name: string;
  topic: string;
  look: NodeLook;
  onOpen: () => void;
  kind?: "gate" | "wait";
}

const HEXAGON_INSET = 18;
const HEXAGON = [
  [HEXAGON_INSET, 1], [NODE_W - HEXAGON_INSET, 1], [NODE_W - 1, NODE_H / 2],
  [NODE_W - HEXAGON_INSET, NODE_H - 1], [HEXAGON_INSET, NODE_H - 1], [1, NODE_H / 2],
].map((point) => point.join(",")).join(" ");

/** A user gate in the pipeline: a hexagon with a pause icon, its label and its state in words; a button that takes
 * the user to the gate on the Overview tab. */
function GateNode({ id, data }: NodeProps<Node<GateNodeData, "gate">>) {
  const { look } = data;
  const Icon = data.kind === "wait" ? Hourglass : CirclePause;
  return (
    <>
      <Handle type="target" position={Position.Top} />
      <svg width={NODE_W} height={NODE_H} className="absolute inset-0" aria-hidden="true">
        <polygon
          points={HEXAGON}
          fill={look.background}
          stroke={look.border}
          strokeWidth={2}
          strokeDasharray={look.borderStyle === "dashed" ? "6 4" : undefined}
        />
      </svg>
      <button
        type="button"
        onClick={data.onOpen}
        aria-details={nodeCardId(id)}
        style={{ color: look.color, opacity: look.muted ? 0.8 : 1 }}
        className="nodrag nopan pointer-events-auto relative flex h-full w-full cursor-pointer flex-col items-center justify-center rounded-md px-6 leading-tight focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <span className={cn("flex max-w-full items-center gap-1 font-mono text-xs font-semibold", look.muted && "line-through")}>
          <Icon className="h-3 w-3 shrink-0" aria-hidden="true" />
          <span className="truncate">{data.name}</span>
        </span>
        <span className="mt-1 max-w-full truncate text-xs">{look.label}</span>
        <span className="sr-only">: {data.topic}. Show this {data.kind ?? "gate"} on the Overview tab</span>
      </button>
      <Handle type="source" position={Position.Bottom} />
    </>
  );
}

const CONDITION_STATES = {
  satisfied: { label: "已满足", Icon: CheckCircle2, color: "text-success" },
  pending: { label: "等待中", Icon: Clock, color: "text-muted-foreground" },
  unsatisfiable: { label: "无法满足", Icon: AlertCircle, color: "text-destructive" },
};

function ConditionJunction({ data }: NodeProps<Node<{ label: string; state: ConditionState }>>) {
  const { label, Icon, color } = CONDITION_STATES[data.state];
  return (
    <div className="flex h-full items-center justify-center">
      <Handle type="target" position={Position.Top} />
      <Badge variant="outline" className={cn("gap-2 bg-card px-2 py-2", color)}>
        {data.label}<Icon className="size-3" aria-hidden="true" />{label}
      </Badge>
      <Handle type="source" position={Position.Bottom} />
    </div>
  );
}

interface ConsultNodeData extends Record<string, unknown> {
  label: string;
  tone: ConsultTone;
  /** Which side of what it hangs on it sits: its tie runs back the other way. */
  side: "left" | "right";
}

/** A consult of the advisor in the pipeline: its kind and how it ended, in a small dashed pill tied by a dashed line
 * to what it hangs on. Its card (`consultCard`) has the rest. */
function ConsultNode({ data }: NodeProps<Node<ConsultNodeData, "consult">>) {
  const look = CONSULT_LOOKS[data.tone];
  return (
    <div
      className="relative flex h-full w-full items-center justify-center rounded-full px-2 text-xs leading-none"
      style={{ background: look.background, color: look.color, border: `1.5px dashed ${look.border}` }}
    >
      <span className="truncate">{data.label}</span>
      <span
        aria-hidden="true"
        className="absolute top-1/2 border-t-[1.5px] border-dashed"
        style={{ width: CONSULT_GAP, borderColor: look.border, [data.side === "left" ? "right" : "left"]: -CONSULT_GAP - 1.5 }}
      />
    </div>
  );
}

const NODE_TYPES = { gate: GateNode, condition: ConditionJunction, consult: ConsultNode };

function PipelineMeasurements({ nodes }: { nodes: Node[] }) {
  const updateNodeInternals = useUpdateNodeInternals();
  useEffect(() => {
    // Async reads replace node objects without changing their size. Refresh the
    // handle measurements too, even when ResizeObserver sees no size change.
    updateNodeInternals(nodes.map((node) => node.id));
  }, [nodes, updateNodeInternals]);
  return null;
}

/** The plan as its dependency graph: each step a node under the steps it depends on (steps without dependencies
 * under the Planner), the steps nothing live depends on leading to the result; a user gate is a hexagon that opens
 * it on the Overview tab (`onOpenGate`). Done steps keep their place and edges when the plan changes; dropped ones
 * stay, dashed and muted, as history. Each node has a card of its details (`NodeCards`); the dropped steps are
 * hidden unless the viewer shows them, and the graph can go full screen (`PipelineToolbar`). */
function PipelineTab({ task, runs, onOpenGate, pinned }: {
  task: TaskDetail; runs: TaskRuns | null; onOpenGate: (step: TaskStep) => void; pinned?: string | null;
}) {
  const evidence = useStepEvidence(task.task_id, stepsNeedEvidence(task.steps || []), task.status, task.steps || []);
  const [hideSkipped, setHideSkipped] = useState(storedHideSkipped);
  const container = useRef<HTMLDivElement>(null);
  const [full, toggleFull] = useFullScreen(container);
  const { nodes, edges, rows, cards, skipped } = useMemo(() => {
    const all = task.steps || [];
    const skipped = all.filter((s) => s.status === "skipped").length;
    const { steps } = shownSteps(all, hideSkipped);
    const ns: Node[] = [];
    const es: Edge[] = [];
    const cards: Record<string, NodeCard> = {};
    const edgeStyle = (live: boolean, running = false) => ({
      stroke: running ? "var(--color-primary)" : live ? "var(--color-muted-foreground)" : "var(--color-border)",
      strokeWidth: 2, strokeDasharray: live ? undefined : "6 4",
    });
    const plannerLook = taskLook(task.status, "Planning and deciding");
    ns.push({
      id: "planner", position: { x: -NODE_W / 2, y: 0 },
      data: { label: <NodeLabel name="Planner" look={plannerLook} /> },
      style: nodeStyle(plannerLook), sourcePosition: Position.Bottom, targetPosition: Position.Top,
    });
    cards.planner = plannerCard(task, plannerLook, runs ?? undefined);

    const consults = task.advisor?.consults ?? [];
    const places = consultPlaces(consults);
    const unfinished = unfinishedCheckpoints(consults);
    // Each consult beside what it hangs on: the plan's after the Planner, a checkpoint before its step, the others
    // after it; several side by side, in time order from left to right.
    const addConsults = (list: AdvisorConsult[], centre: { x: number; y: number }, side: "left" | "right", owner: string) =>
      list.forEach((consult, i) => {
        const id = `consult:${consult.id}`;
        const tone = consultTone(consult);
        const left = side === "right" ? centre.x + NODE_W / 2 + CONSULT_GAP + i * CONSULT_SLOT
          : centre.x - NODE_W / 2 - (list.length - i) * CONSULT_SLOT;
        ns.push({
          id, type: "consult", position: { x: left, y: centre.y + CONSULT_TOP },
          ariaLabel: `${owner}: ${consultLabel(consult)}`, data: { label: consultLabel(consult), tone, side },
          style: { width: CONSULT_W, height: CONSULT_H, padding: 0, background: "transparent", border: "none",
                   pointerEvents: "all" },
        });
        cards[id] = consultCard(consult, { ...CONSULT_LOOKS[tone], label: consultResult(consult) });
      });
    addConsults(places.plan, { x: 0, y: 0 }, "right", "Planner");

    if (all.length === 0) {
      const look = { ...STEP_LOOKS.pending, borderStyle: "dashed" as const, label: "Waiting for the plan" };
      ns.push({
        id: "waiting", position: { x: -NODE_W / 2, y: ROW_H },
        data: { label: <NodeLabel name="Steps" look={look} /> },
        style: nodeStyle(look), sourcePosition: Position.Bottom, targetPosition: Position.Top,
      });
      cards.waiting = { name: "Steps", look, roles: [],
                        sections: [{ kind: "text", title: "Plan", text: "The Planner has not planned the steps yet." }] };
      es.push({ id: "e-planner-waiting", source: "planner", target: "waiting", animated: true, style: edgeStyle(true) });
      return { nodes: described(ns), edges: es, rows: 2, cards, skipped };
    }

    // The steps drawn, laid out without the hidden ones; a card still names every step it depends on.
    const byId = new Map(steps.map((s) => [s.id, s]));
    const allById = new Map(all.map((s) => [s.id, s]));
    const gates = new Map((task.gates ?? []).map((gate) => [gate.step_id, gate]));
    const waits = new Map((task.waits ?? []).map((wait) => [wait.step_id, wait]));
    const active = isActiveTask(task);
    // Each step's look as its node draws it: a gate's by its gate (whose turn it is while it is discussed, the
    // Planner's only while the task runs, as the gate's panel says).
    const lookOf = (step: TaskStep): NodeLook => {
      if (step.kind === "wait") return waitLook(step, waits.get(step.id));
      if (step.kind !== "gate") return stepLook(step.status);
      const gate = gates.get(step.id);
      const turn = gate && gateTurn(gate, active);
      return turn ? GATE_TURN_LOOKS[turn] : GATE_LOOKS[gateState(step, gate)];
    };
    const junctions = conditionNodes(steps);
    const levels = stepLevels(steps);
    const why = droppedBecause(task.journal || [], all);
    const worktrees = workspacesByStep(task);
    // Room between the columns for the consults beside the steps: the most any step has before it and after it.
    const most = (side: Map<string, AdvisorConsult[]>) => Math.max(0, ...steps.map((s) => side.get(s.id)?.length ?? 0));
    const x = stepColumns(steps, levels, NODE_W + GAP_X + (most(places.before) + most(places.after)) * CONSULT_SLOT);
    const depth = steps.length ? Math.max(...levels.values()) : -1;

    for (const node of junctions) {
      const step = byId.get(node.stepId)!;
      const state = node.id === `${step.id}:a0` && step.accept_state != null ? step.accept_state
        : node.id === `${step.id}:c0` && step.ready_state != null ? step.ready_state
        : conditionState(node.condition, all, task.gates ?? [], task.waits ?? []);
      ns.push({
        id: node.id, type: "condition", focusable: true,
        className: "rounded-md focus-visible:outline-2 focus-visible:outline-primary focus-visible:outline-offset-2",
        ariaLabel: `${step.step_key || step.id}：${node.label}，${CONDITION_STATES[state].label}`,
        position: { x: (x.get(node.id) ?? 0) - NODE_W / 2, y: ROW_H * (1 + (levels.get(node.id) ?? 0)) },
        data: { label: node.label, state },
        ...(node.acceptance && { domAttributes: { title: `${step.step_key || step.id} 已接受：${step.status === "verified" ? "是" : "否"}` } }),
        style: { width: NODE_W, height: NODE_H, padding: 0, background: "transparent", border: "none" },
      });
    }
    const junctionById = new Map(junctions.map((node) => [node.id, node]));
    for (const { source, target, on } of dependencyEdges(steps)) {
      const step = byId.get(target) ?? byId.get(junctionById.get(target)!.stepId)!;
      const fromLive = source === "planner" || (byId.get(source) ?? junctionById.get(source))?.status !== "skipped";
      const running = step.status === "dispatched";
      es.push({ id: `dep:${source}->${target}`, source, target, animated: running,
        style: { ...edgeStyle(step.status !== "skipped" && fromLive, running),
          ...(byId.get(source)?.kind === "review" && !junctions.some((node) => node.depends_on.includes(source))
            ? { strokeDasharray: "6 4" } : {}) },
        ...(on === "completed" || on === "passed" ? {
          label: on === "completed" ? "完成" : "通过",
          labelStyle: { fill: "var(--color-foreground)" }, labelBgStyle: { fill: "var(--color-card)" },
        } : {}),
      });
    }

    const dependedOn = new Set(steps.filter((s) => s.status !== "skipped" && s.kind !== "review").flatMap((s) => s.depends_on ?? []));
    const ends = steps.filter((s) => s.status !== "skipped" && s.kind !== "review" && !dependedOn.has(s.id));
    for (const step of steps) {
      const name = step.step_key || `step ${step.step_index + 1}`;
      const position = { x: (x.get(step.id) ?? 0) - NODE_W / 2, y: ROW_H * (1 + (levels.get(step.id) ?? 0)) };
      const centre = { x: x.get(step.id) ?? 0, y: position.y };
      addConsults(places.before.get(step.id) ?? [], centre, "left", name);
      addConsults(places.after.get(step.id) ?? [], centre, "right", name);
      if (step.kind === "gate" || step.kind === "wait") {
        const look = lookOf(step);
        ns.push({
          id: step.id, type: "gate", position, focusable: false,
          data: { name, kind: step.kind, topic: step.instruction, look, onOpen: () => onOpenGate(step) },
          style: { width: NODE_W, height: NODE_H, padding: 0, background: "transparent", border: "none" },
        });
        cards[step.id] = step.kind === "wait"
          ? waitCard(step, waits.get(step.id), { look, lookOf, stepsById: allById })
          : gateCard(step, gates.get(step.id), { look, lookOf, stepsById: allById, active });
      }
      if (step.kind === "gate" || step.kind === "wait") continue;
      const required = junctions.some((node) => node.acceptance && node.depends_on.includes(step.id));
      const advisory = step.kind === "review" && !required;
      const reviewLook = step.kind === "review" && step.status === "verified"
        ? { ...stepLook(step.result?.passed || step.result?.status === "passed_by_adjudication" ? "verified" : "failed"),
            label: step.result?.passed || step.result?.status === "passed_by_adjudication" ? "通过" : "未通过" } : stepLook(step.status);
      const look = advisory ? { ...reviewLook, borderStyle: "dashed" as const } : reviewLook;
      // Its seats' messages in the task's room (keyed as the room keys its seats).
      const room = task.room?.by_step[step.step_key || step.id];
      const note = [unfinished.has(step.id) ? CHECKPOINT_UNFINISHED : "", advisory ? "建议" : "",
                    step.retries ? `retry ${step.retries}` : "", roomNote(room),
                    runs?.explorers?.filter((run) => run.record.metadata?.step_id === step.id).length
                      ? `${runs.explorers.filter((run) => run.record.metadata?.step_id === step.id).length} explorers` : ""].filter(Boolean).join(" · ");
      ns.push({
        id: step.id,
        position,
        data: { label: <NodeLabel name={name} look={look} role={stepRoles(step, false) || undefined}
                                  detail={step.instruction} note={note || undefined} /> },
        style: nodeStyle(look), sourcePosition: Position.Bottom, targetPosition: Position.Top,
      });
      const card = stepCard(step, { taskId: task.task_id, active, look, lookOf, stepsById: allById,
                                    skippedBecause: why.get(step.id), workspaces: worktrees.get(step.id), room,
                                    runs: runs ?? undefined, evidence });
      cards[step.id] = unfinished.has(step.id) ? { ...card, sections: [{ kind: "text", title: CHECKPOINT_UNFINISHED,
        tone: "destructive", text: "Its checkpoint consult of the advisor ended without an answer; the step went on without it." },
        ...card.sections] } : card;
    }

    // The result sits under the steps that lead to it, so its edges do not cross the dropped steps above it.
    const resultX = ends.length ? ends.reduce((sum, s) => sum + (x.get(s.id) ?? 0), 0) / ends.length : 0;
    const resultLook = taskLook(task.status, "In progress");
    ns.push({
      id: "result", position: { x: resultX - NODE_W / 2, y: ROW_H * (2 + depth) },
      data: { label: <NodeLabel name="Result" look={resultLook} /> },
      style: nodeStyle(resultLook), targetPosition: Position.Top,
    });
    cards.result = resultCard(task, resultLook);
    for (const step of ends) {
      es.push({ id: `end:${step.id}`, source: step.accept_when ? `${step.id}:a0` : step.id, target: "result", style: edgeStyle(true) });
    }
    return { nodes: described(ns), edges: es, rows: depth + 3, cards, skipped };
  }, [task, runs, hideSkipped, onOpenGate, evidence]);
  const changeHideSkipped = (hide: boolean) => {
    setHideSkipped(hide);
    storeHideSkipped(hide);
  };
  // The fits made before the toolbar measures the graph: below lg the graph spans the window, and from lg it is far
  // wider than a phone, so the window's width decides as the graph's would.
  const minZoom = fitMinZoom(window.innerWidth);

  return (
    // Taller for a deeper plan, so its labels stay readable before any zoom; full screen, the whole screen (the
    // browser's, or a fixed overlay where the browser has none).
    <div
      ref={container}
      className={cn("w-full bg-background", full === "overlay" && "fixed inset-0 z-50")}
      style={full === "off" ? { height: Math.min(860, Math.max(420, rows * 90)) } : undefined}
    >
      <ReactFlow
        style={PIPELINE_THEME}
        nodes={nodes}
        edges={edges}
        nodeTypes={NODE_TYPES}
        fitView
        fitViewOptions={{ padding: FIT_PADDING, minZoom }}
        minZoom={0.15}
        colorMode="dark"
        proOptions={{ hideAttribution: true }}
        nodesDraggable={false}
        nodesConnectable={false}
        elementsSelectable={false}
        // A quick second tap on a node closes its card; it does not zoom too.
        zoomOnDoubleClick={false}
        defaultEdgeOptions={{ type: "smoothstep" }}
      >
        <Background color="var(--color-border)" gap={20} />
        <Controls showInteractive={false} fitViewOptions={{ minZoom }} />
        <PipelineMeasurements nodes={nodes} />
        <NodeCards cards={cards} pinned={pinned} />
        <PipelineToolbar skipped={skipped} hideSkipped={hideSkipped} onHideSkipped={changeHideSkipped}
                         full={full !== "off"} onToggleFull={toggleFull} />
      </ReactFlow>
    </div>
  );
}

// --- Project ---

/** The task's project, with a select to move it to another one (any status). */
function TaskProjectControl({
  task,
  onMoved,
}: {
  task: TaskDetail;
  onMoved: (projectId: string, projectName: string) => void;
}) {
  const { projects } = useProjects();
  // The project picked but not saved yet; null shows the task's own.
  const [picked, setPicked] = useState<string | null>(null);
  const target = picked ?? task.project_id;
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [moved, setMoved] = useState(false);

  useEffect(() => {
    if (!moved) return;
    const timer = setTimeout(() => setMoved(false), 3000);
    return () => clearTimeout(timer);
  }, [moved]);

  const move = async () => {
    setSaving(true);
    setError("");
    try {
      const result = await setTaskProject(task.task_id, target);
      onMoved(result.project_id, result.project_name);
      setPicked(null);
      setMoved(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const options = projects ?? [];
  const listed = options.some((p) => p.project_id === task.project_id);

  return (
    <span className="flex items-center gap-1.5">
      <Folder className="h-3.5 w-3.5 text-muted-foreground" />
      <select
        aria-label="Project"
        value={target}
        onChange={(e) => {
          setPicked(e.target.value === task.project_id ? null : e.target.value);
          setError("");
          setMoved(false);
        }}
        className="h-6 max-w-[14rem] rounded-md border border-input bg-transparent px-1.5 text-xs text-foreground pointer-coarse:h-11"
      >
        {!listed && <option value={task.project_id}>{task.project_name || task.project_id}</option>}
        {options.map((p) => (
          <option key={p.project_id} value={p.project_id}>{p.name}</option>
        ))}
      </select>
      {target !== task.project_id && (
        <>
          <button
            type="button"
            onClick={move}
            disabled={saving}
            className="flex items-center gap-1 rounded-md bg-primary px-2 py-0.5 text-xs text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50"
          >
            {saving && <Loader2 className="h-3 w-3 animate-spin" />}
            Move
          </button>
          <button
            type="button"
            onClick={() => {
              setPicked(null);
              setError("");
            }}
            className="rounded-md px-1.5 py-0.5 text-xs text-muted-foreground hover:text-foreground transition-colors"
          >
            Cancel
          </button>
        </>
      )}
      {moved && (
        <span role="status" className="flex items-center gap-1 text-xs text-success">
          <CheckCircle2 className="h-3 w-3" />
          Moved to {task.project_name}
        </span>
      )}
      {error && <span role="alert" className="text-xs text-destructive">{error}</span>}
    </span>
  );
}

// --- Main Page ---

interface TaskDetailPageProps {
  taskId: string;
  gateStep?: string | null;
  /** The tab the address names; with `onTab`, the page shows it and changes it through the address. */
  tab?: string | null;
  /** A step database id: the Pipeline opens that step's card. */
  focusStep?: string | null;
  onTab?: (tab: Tab) => void;
  /** The Room tab's filters the address names, and how it changes them (with `onTab`). */
  roomFilter?: string | null;
  roomRole?: string | null;
  onRoomFilter?: (filter: RoomFilter, role: string) => void;
  onBack: () => void;
}

type Restart = { phase: "requesting"; controller: AbortController } |
  { phase: "accepted"; controller: AbortController; before: TaskDetail; terminal?: string };

const ARCHIVABLE_STATUSES = new Set(["stopped", "draft", "init", "failed", "cancelled", "completed"]);

/** A task's page, new for each task: when the hash moves to another task, its page opens as a fresh load opens it,
 * on its Overview, without the previous task's data, tab, start error or open confirmation. */
export function TaskDetailRoute(props: TaskDetailPageProps) {
  return <TaskDetailPage key={props.taskId} {...props} />;
}

function TaskDetailPage({ taskId, gateStep, tab: tabParam, focusStep, onTab, roomFilter, roomRole, onRoomFilter, onBack }: TaskDetailPageProps) {
  const { tx } = useLocale();
  const chatAvailability = useTaskChatTargets(true, "once");
  const [task, setTask] = useState<TaskDetail | null>(null);
  const taskRuns = useTaskRuns(task);
  const [error, setError] = useState("");
  const [actionError, setActionError] = useState("");
  /** Start over waits for its confirmation: it deletes the task's steps and plan. */
  const [confirmStartOver, setConfirmStartOver] = useState(false);
  // Below lg the header's secondary details (task id, project, schedule, creator) are folded until asked for.
  const [details, setDetails] = useState(false);
  const folded = details ? "" : "max-lg:hidden";
  const [localTab, setLocalTab] = useState<Tab>("overview");
  const tab: Tab = onTab ? parseTab(tabParam) : localTab;
  const setTab = useCallback((next: Tab) => (onTab ? onTab(next) : setLocalTab(next)), [onTab]);
  // Bumped when the task runs again, so the page polls it again.
  const [runs, setRuns] = useState(0);
  // The ref locks synchronous clicks; state also keeps every restart control disabled.
  const restart = useRef<Restart | null>(null);
  const [restartPending, setRestartPending] = useState(false);
  const stopInFlight = useRef(false);
  const [stopPending, setStopPending] = useState(false);
  const [archived, setArchived] = useState(false);
  const [archivePending, setArchivePending] = useState(false);
  const archiveProbed = useRef(false);
  const activeTaskId = useRef(taskId);
  const [activityGeneration, setActivityGeneration] = useState(0);
  useEffect(() => {
    activeTaskId.current = taskId;
    archiveProbed.current = false;
    return () => {
      activeTaskId.current = "";
      restart.current?.controller.abort();
      restart.current = null;
      stopInFlight.current = false;
      setStopPending(false);
    };
  }, [taskId]);

  const isArchivable = task != null && ARCHIVABLE_STATUSES.has(task.status);
  useEffect(() => {
    if (!isArchivable || archiveProbed.current) return;
    archiveProbed.current = true;
    const controller = new AbortController();
    void (async () => {
      try {
        const res = await callV1<{ items?: { task_id: string }[] }>(
          "/api/v1/tasks/archived_list",
          {},
          { signal: controller.signal },
        );
        if (controller.signal.aborted || !res || !("items" in res) || !Array.isArray(res.items)) return;
        setArchived(res.items.some((item) => item.task_id === taskId));
      } catch {
        // Silently ignore when archived_list is unavailable or unmocked.
      }
    })();
    return () => controller.abort();
  }, [isArchivable, taskId]);
  // The gate step a Pipeline node asked to show on the Overview tab, until it is shown.
  const [gateFocus, setGateFocus] = useState<TaskStep | null>(null);
  const openGate = useCallback((step: TaskStep) => {
    setGateFocus(step);
    if (tab !== "overview") setTab("overview");
  }, [tab, setTab]);
  const gateShown = useCallback(() => setGateFocus(null), []);
  const linkedGate = useRef<string | null>(null);
  useEffect(() => {
    if (!task || !gateStep || linkedGate.current === gateStep) return;
    const step = task.steps.find((s) => s.kind === "gate" && s.step_key === gateStep);
    if (!step) return;
    linkedGate.current = gateStep;
    openGate(step);
  }, [task, gateStep, openGate]);

  useEffect(() => {
    let stopped = false;
    const stop = startRealtimeTopic(["task.changed", "gate.changed", "task.activity"], async (signal) => {
      const request = restart.current;
      try {
        const t = await fetchTaskDetail(taskId, signal);
        if (stopped) return;
        if (restart.current !== request || request?.phase === "requesting") return false;
        setError("");
        const terminal = ["completed", "failed", "cancelled", "stopped", "init"].includes(t.status);
        if (request?.phase === "accepted") {
          const before = request.before;
          // Detail reads are not atomic: a run count can be new while the task row is still terminal.
          // Require the same changed terminal snapshot twice; a running task acknowledges immediately.
          const endChanged = t.attempt_ended_at != null && t.attempt_ended_at !== before.attempt_ended_at;
          const changed = t.status !== before.status || endChanged;
          // A new end marker includes Stop (completed_at stays null); lifetime audit rows may still say running
          // after a failed terminal write. Aggregate counts alone cannot identify a new attempt.
          const settled = endChanged || !t.cost?.running;
          const snapshot = JSON.stringify([t.status, t.attempt_ended_at, t.cost?.runs]);
          if (terminal && (!changed || !settled || request.terminal !== snapshot)) {
            request.terminal = changed && settled ? snapshot : undefined;
            return false;
          }
          restart.current = null;
          setRestartPending(false);
          setActivityGeneration((n) => n + 1);
          if (t.status === "failed") setActionError(t.error || t.result_summary || "The task failed to start.");
        }
        setTask(t);
        return terminal;
      } catch (e) {
        if (!stopped) setError(e instanceof Error ? e.message : String(e));
      }
    }, {
      fallbackPollMs: 2000,
      filter: (_topic, data) => !data.task_id || data.task_id === taskId,
    });
    return () => { stopped = true; stop(); };
  }, [taskId, runs]);

  const handleStop = async () => {
    if (stopInFlight.current) return;
    const targetTaskId = taskId;
    stopInFlight.current = true;
    setStopPending(true);
    setActionError("");
    try {
      await stopTask(targetTaskId);
    } catch (err) {
      if (activeTaskId.current === targetTaskId) {
        setActionError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (activeTaskId.current === targetTaskId) {
        stopInFlight.current = false;
        setStopPending(false);
      }
    }
  };

  const handleArchive = async () => {
    if (!task || archivePending) return;
    const targetTaskId = taskId;
    setArchivePending(true);
    setActionError("");
    try {
      const res = await callV1<{ task_id: string; status: string; archived: boolean }>(
        "/api/v1/tasks/archive",
        { task_id: targetTaskId },
      );
      if (activeTaskId.current === targetTaskId && res && "archived" in res) {
        setArchived(Boolean(res.archived));
      }
    } catch (err) {
      if (activeTaskId.current === targetTaskId) {
        setActionError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (activeTaskId.current === targetTaskId) setArchivePending(false);
    }
  };

  const handleUnarchive = async () => {
    if (!task || archivePending) return;
    const targetTaskId = taskId;
    setArchivePending(true);
    setActionError("");
    try {
      const res = await callV1<{ task_id: string; status: string; archived: boolean }>(
        "/api/v1/tasks/unarchive",
        { task_id: targetTaskId },
      );
      if (activeTaskId.current === targetTaskId && res && "archived" in res) {
        setArchived(Boolean(res.archived));
      }
    } catch (err) {
      if (activeTaskId.current === targetTaskId) {
        setActionError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (activeTaskId.current === targetTaskId) setArchivePending(false);
    }
  };

  // A ready task is started; a stopped, failed or cancelled one goes on from its saved plan, or is planned anew.
  const start = async (startOver: boolean) => {
    if (!task || restart.current) return;
    const request: Restart = { phase: "requesting", controller: new AbortController() };
    restart.current = request;
    setRestartPending(true);
    setActionError("");
    try {
      // Polling stopped at the old terminal row. Read again before Start so late Stop writes are not
      // mistaken for the requested run, including a run that finishes before its first detail read.
      const before = await fetchTaskDetail(taskId, request.controller.signal);
      if (restart.current !== request) return;
      await (before.status === READY_STATUS ? startReadyTask(taskId) : startTask(taskId, { startOver }));
      if (restart.current !== request) return;
      restart.current = { phase: "accepted", controller: request.controller, before };
      setConfirmStartOver(false); setRuns((n) => n + 1);
    } catch (err) {
      if (restart.current !== request) return;
      restart.current = null;
      setRestartPending(false);
      setConfirmStartOver(false);
      setActionError(err instanceof Error ? err.message : String(err));
    }
  };

  const isEmployeeTask = task?.coordinator_mode === "employee";
  const [liveWorkers, setLiveWorkers] = useState<LiveWorkerSummary[]>([]);
  const [liveWorkersLoaded, setLiveWorkersLoaded] = useState(false);
  const [liveWorkersError, setLiveWorkersError] = useState("");
  const [liveWorkersReload, setLiveWorkersReload] = useState(0);
  const [employeeActivityTick, setEmployeeActivityTick] = useState(0);
  const liveWorkersRef = useRef<LiveWorkerSummary[]>([]);
  liveWorkersRef.current = liveWorkers;

  useEffect(() => {
    if (!isEmployeeTask) {
      setLiveWorkers([]);
      setLiveWorkersLoaded(false);
      setLiveWorkersError("");
      return;
    }
    const ctrl = new AbortController();
    let alive = true;
    setLiveWorkersError("");
    listLiveWorkers(taskId, ctrl.signal)
      .then((res) => {
        if (!alive || ctrl.signal.aborted) return;
        setLiveWorkers(res.workers);
        setLiveWorkersLoaded(true);
        setLiveWorkersError("");
      })
      .catch((err: unknown) => {
        if (!alive || ctrl.signal.aborted) return;
        setLiveWorkersLoaded(true);
        setLiveWorkersError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      alive = false;
      ctrl.abort();
    };
  }, [taskId, isEmployeeTask, runs, liveWorkersReload, task?.status, task?.cost?.runs, task?.cost?.running]);

  useEffect(() => {
    if (!isEmployeeTask) return;
    return realtimeHub.subscribe(["live_worker.state", "task.activity"], (topic, data) => {
      if (data.task_id !== taskId) return;
      if (topic === "task.activity") {
        setEmployeeActivityTick((n) => n + 1);
        return;
      }
      const ev = data as unknown as LiveWorkerStateEvent;
      if (ev.worker && typeof ev.worker === "object") {
        const incoming = ev.worker;
        setLiveWorkers((prev) => {
          const exists = prev.some((w) => w.dispatch_id === incoming.dispatch_id);
          return exists
            ? prev.map((w) => (w.dispatch_id === incoming.dispatch_id ? { ...w, ...incoming } : w))
            : [...prev, incoming];
        });
      } else if (typeof ev.dispatch_id === "string" && ev.dispatch_id) {
        const matched = liveWorkersRef.current.some((w) => w.dispatch_id === ev.dispatch_id);
        if (matched) {
          setLiveWorkers((prev) =>
            prev.map((w) => {
              if (w.dispatch_id !== ev.dispatch_id) return w;
              return {
                ...w,
                ...(typeof ev.state === "string" && ev.state ? { state: ev.state as LiveWorkerSummary["state"] } : {}),
                ...(ev.review_verdict !== undefined ? { review_verdict: ev.review_verdict as LiveWorkerSummary["review_verdict"] } : {}),
              };
            }),
          );
        } else {
          setLiveWorkersReload((n) => n + 1);
        }
      }
      setEmployeeActivityTick((n) => n + 1);
    });
  }, [taskId, isEmployeeTask]);

  const agentIdsByRecordId = useMemo(() => {
    const map = new Map<number, string>();
    if (!taskRuns.runs) return map;
    for (const r of taskRuns.runs.planner) map.set(r.id, r.agent_id);
    for (const r of taskRuns.runs.worker) map.set(r.id, r.agent_id);
    for (const r of taskRuns.runs.reviewer) map.set(r.id, r.agent_id);
    for (const c of taskRuns.runs.consults ?? []) map.set(c.record.id, c.record.agent_id);
    for (const e of taskRuns.runs.explorers ?? []) map.set(e.record.id, e.record.agent_id);
    return map;
  }, [taskRuns.runs]);

  const liveWorkerSignature = liveWorkers
    .map((w) => `${w.dispatch_id}:${w.state}:${w.turn_count}`)
    .join(",");
  const runTreeRefreshKey = task
    ? isEmployeeTask
      ? `${task.status}:${task.cost?.runs}:${task.cost?.running}:${liveWorkerSignature}:${employeeActivityTick}`
      : `${task.status}:${task.cost?.runs}:${task.cost?.running}`
    : "";

  const hasHistoricalSteps = (task?.steps?.length ?? 0) > 0;
  // Hide legacy Pipeline tab for employee tasks unless historical steps exist or mode is planner.
  const showPipelineTab = !task || !isEmployeeTask || hasHistoricalSteps || task.coordinator_mode === "planner";
  const effectiveTab: Tab = !showPipelineTab && tab === "pipeline" ? "overview" : tab;

  const tabs: { id: Tab; label: string; title?: string; icon: React.ElementType }[] = [
    { id: "overview", label: tx("概览", "Overview"), icon: Activity },
    ...(showPipelineTab ? [{ id: "pipeline" as const, label: "Pipeline", icon: GitBranch }] : []),
    { id: "room", label: tx("协作室", "Room"), icon: MessagesSquare },
    { id: "agents", label: tx("智能体", "Agents"), title: tx("智能体配置与全部运行轨迹", "Agent profiles & run traces"), icon: Bot },
    { id: "run-tree", label: tx("运行树与轨迹", "Run tree"), title: tx("运行树与每轮执行轨迹", "Run tree & Agent Traces"), icon: Network },
    { id: "sessions", label: tx("实时活动", "Sessions"), title: tx("任务实时活动日志", "Live task activity stream"), icon: Terminal },
    { id: "conversation", label: tx("对话", "Conversation"), icon: MessageSquare },
  ];

  return (
    <div className="flex h-full flex-col">
      {/* Header. Below lg it keeps to one row (a phone: a row of status and actions over a two-line title), and the
          task id, project, schedule and creator fold away behind Details, so the tab content keeps the screen. */}
      <div className="border-b border-border px-5 py-2 lg:py-3">
        <div className="flex items-center gap-3 max-sm:flex-wrap max-sm:gap-y-2">
          <button
            type="button"
            onClick={onBack}
            aria-label="Back to tasks"
            title="Back to tasks"
            className="flex h-8 w-8 items-center justify-center rounded-md hover:bg-accent transition-colors pointer-coarse:-m-1.5 pointer-coarse:h-11 pointer-coarse:w-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          </button>
          <div className="min-w-0 flex-1 max-sm:contents sm:max-lg:flex sm:max-lg:flex-wrap sm:max-lg:items-center sm:max-lg:gap-x-2">
            <TaskHeading
              task={task}
              taskId={taskId}
              onRenamed={() => { fetchTaskDetail(taskId).then(setTask, () => {}); }}
              className="max-sm:order-1 max-sm:basis-full sm:max-lg:min-w-48 sm:max-lg:flex-1"
            />
            <div className="flex items-center gap-2 mt-0.5 flex-wrap max-lg:mt-0 max-sm:min-w-0 max-sm:flex-1">
              <span className={cn("text-xs text-muted-foreground", folded)}>{taskId}</span>
              {task && taskStatusBadge(task.status)}
              {task && archived && <Badge variant="outline" className="text-sm">已归档</Badge>}
              {task && <span className={cn("contents", folded)}><ScheduledBadge task={task} /></span>}
              {task?.continues_schedule_session && !isEmployeeTask && (
                <span className={cn("text-xs text-muted-foreground", folded)}>continues the schedule&apos;s Planner session</span>
              )}
              {task && isActiveTask(task) && (
                isEmployeeTask
                  ? employeePhaseBadge(task, liveWorkers, tx)
                  : (task.phase && task.phase !== task.status ? phaseBadge(task, true) : null)
              )}
              {task && (
                <span className={cn("contents", folded)}>
                  <TaskProjectControl
                    task={task}
                    onMoved={(projectId, projectName) =>
                      setTask((t) => (t ? { ...t, project_id: projectId, project_name: projectName } : t))
                    }
                  />
                </span>
              )}
              {task && (
                <button
                  type="button"
                  onClick={() => setDetails(!details)}
                  aria-expanded={details}
                  className="flex h-6 items-center gap-1 rounded-md px-1.5 text-xs text-muted-foreground hover:bg-accent hover:text-foreground transition-colors pointer-coarse:-my-2.5 pointer-coarse:h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring lg:hidden"
                >
                  Details
                  <ChevronDown className={cn("h-3.5 w-3.5", details && "rotate-180")} aria-hidden="true" />
                </button>
              )}
            </div>
            {task && <TaskCreatedBy task={task} className={cn("max-sm:order-2 max-lg:basis-full", folded)} />}
          </div>
          {task && <TaskChatEntry taskId={taskId} availability={chatAvailability} coordinatorMode={task.coordinator_mode} />}
          {task && isActiveTask(task) && (
            <button
              type="button"
              disabled={stopPending}
              onClick={handleStop}
              className="flex items-center gap-1.5 rounded-md border border-warning/50 px-3 py-1.5 text-xs font-medium text-warning hover:bg-warning/10 transition-colors disabled:opacity-50 pointer-coarse:-my-2 pointer-coarse:min-h-11"
            >
              {stopPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <Pause className="h-3.5 w-3.5" />}
              Stop
            </button>
          )}
          {task && confirmStartOver && (
            <div className="flex shrink-0 items-center gap-1.5">
              <span className="text-xs text-muted-foreground">
                {isEmployeeTask && !hasHistoricalSteps
                  ? tx("从头重新开始任务？", "Restart from scratch?")
                  : "Delete its steps?"}
              </span>
              <button
                type="button"
                onClick={() => start(true)}
                disabled={restartPending}
                title={
                  isEmployeeTask && !hasHistoricalSteps
                    ? tx("释放当前席位并按需求重新启动任务", "Release active workers and restart this task from its requirement")
                    : "Delete the task's steps, plan and Planner session, then plan it anew from its requirement"
                }
                className="rounded-md px-3 py-1.5 text-xs font-medium bg-destructive text-destructive-foreground hover:bg-destructive/90 transition-colors disabled:opacity-50 pointer-coarse:-my-2 pointer-coarse:min-h-11"
              >
                Start over
              </button>
              <button
                type="button"
                onClick={() => setConfirmStartOver(false)}
                className="rounded-md px-2 py-1.5 text-xs text-muted-foreground hover:text-foreground transition-colors pointer-coarse:-my-2 pointer-coarse:min-h-11"
              >
                No
              </button>
            </div>
          )}
          {task && !confirmStartOver && ["stopped", "failed", "cancelled", "init"].includes(task.status) && (
            <>
              <button
                type="button"
                onClick={() => start(false)}
                disabled={restartPending}
                title={task.status === READY_STATUS ? undefined : "Continue from the saved plan: accepted steps are kept"}
                className="flex items-center gap-1.5 rounded-md border border-success/50 px-3 py-1.5 text-xs font-medium text-success hover:bg-success/10 transition-colors disabled:opacity-50 pointer-coarse:-my-2 pointer-coarse:min-h-11"
              >
                <Play className="h-3.5 w-3.5" />
                Start
              </button>
              {task.status !== READY_STATUS && (
                <button
                  type="button"
                  onClick={() => setConfirmStartOver(true)}
                  disabled={restartPending}
                  aria-label="Start over"
                  title="Start over: delete its steps and plan it anew"
                  className="flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-xs font-medium text-muted-foreground hover:bg-accent hover:text-foreground transition-colors disabled:opacity-50 pointer-coarse:-my-2 pointer-coarse:min-h-11"
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                  <span className="hidden sm:inline">Start over</span>
                </button>
              )}
            </>
          )}
          {task && !confirmStartOver && isArchivable && (
            archived ? (
              <button
                type="button"
                onClick={() => void handleUnarchive()}
                disabled={archivePending || restartPending}
                aria-label="恢复归档"
                title="恢复归档（重新显示在活跃列表和待关注计数中）"
                className="flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-xs font-medium text-muted-foreground hover:bg-accent hover:text-foreground transition-colors disabled:opacity-50 pointer-coarse:-my-2 pointer-coarse:min-h-11"
              >
                {archivePending ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <ArchiveRestore className="h-3.5 w-3.5" aria-hidden="true" />}
                <span>恢复归档</span>
              </button>
            ) : (
              <button
                type="button"
                onClick={() => void handleArchive()}
                disabled={archivePending || restartPending}
                aria-label="归档"
                title="归档任务（保留状态与历史，从活跃列表和待关注计数中隐藏）"
                className="flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-xs font-medium text-muted-foreground hover:bg-accent hover:text-foreground transition-colors disabled:opacity-50 pointer-coarse:-my-2 pointer-coarse:min-h-11"
              >
                {archivePending ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <Archive className="h-3.5 w-3.5" aria-hidden="true" />}
                <span>归档</span>
              </button>
            )
          )}
        </div>
        {actionError && <p role="alert" className="mt-1 text-xs text-destructive">{actionError}</p>}
        {task?.network_pause && <div role="status" aria-label="网络暂停状态"
          className="mt-2 space-y-1 rounded-md border border-warning/50 p-3 text-sm break-words">
          <p className="font-medium text-warning">{task.network_pause.state === "paused" ? "网络暂停" : "等待人工处理"}</p>
          <p>{task.network_pause.reason}</p>
          <p className="text-xs text-muted-foreground">{task.network_pause.state === "paused"
            ? "连接恢复后自动继续；暂停期间不调用模型。"
            : "网络暂停已达到时限，请检查网络后停止并重新启动任务。"}</p>
        </div>}

        {task && <TaskCollaborationScorecard taskId={taskId} />}

        {/* Tabs */}
        <TabStrip label="Task" selected={effectiveTab} className="mt-2 gap-1 lg:mt-3 [--gutter:--spacing(5)]">
          {tabs.map(({ id, label, title, icon: Icon }) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={effectiveTab === id}
              title={title}
              onClick={() => setTab(id)}
              className={cn(
                "flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md px-3 py-1.5 text-sm font-medium transition-colors pointer-coarse:min-h-11",
                effectiveTab === id
                  ? "bg-primary/10 text-primary"
                  : "text-muted-foreground hover:bg-accent hover:text-foreground",
              )}
            >
              <Icon className="h-3.5 w-3.5" />
              {label}
            </button>
          ))}
        </TabStrip>
      </div>

      {/* Content */}
      <div className="flex-1 overflow-y-auto">
        {error && !task && (
          <div className="flex h-full items-center justify-center">
            <p className="text-sm text-destructive">{error}</p>
          </div>
        )}

        {!task && !error && (
          <div className="flex h-full items-center justify-center">
            <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
          </div>
        )}

        {task && effectiveTab === "overview" && (
          <OverviewTab
            task={task}
            liveWorkers={liveWorkers}
            liveWorkersLoaded={liveWorkersLoaded}
            liveWorkersError={liveWorkersError}
            taskRuns={taskRuns.runs}
            onContinued={() => setRuns((n) => n + 1)}
            onOpenAgents={() => setTab("agents")}
            onOpenRunTree={() => setTab("run-tree")}
            onRetryLiveWorkers={() => setLiveWorkersReload((n) => n + 1)}
            onRoleEdited={() => setRuns((n) => n + 1)}
            onGateChanged={(gate) => {
              // Show whom the gate waits for now, then read the whole task again.
              setTask((t) => (t ? { ...t, gates: t.gates.map((g) => (g.step_id === gate.step_id ? gate : g)) } : t));
              setRuns((n) => n + 1);
            }}
            gateFocus={gateFocus}
            onGateShown={gateShown}
          />
        )}
        {task && effectiveTab === "run-tree" && (
          <RunTree taskId={taskId} refreshKey={runTreeRefreshKey} agentIdsByRecordId={agentIdsByRecordId} />
        )}
        {task && effectiveTab === "pipeline" && showPipelineTab && (
          <>
            {isEmployeeTask && hasHistoricalSteps && (
              <div
                data-pipeline-readonly-notice=""
                className="mx-4 mt-4 rounded-md border border-border bg-muted/35 px-3 py-2 text-xs text-muted-foreground"
              >
                {tx(
                  "已保留历史只读 Pipeline 视图，展示自治协作室启用前记录的步骤。",
                  "Read-only historical Pipeline view preserved for steps recorded before autonomous room execution.",
                )}
              </div>
            )}
            {(task.holds !== undefined || task.journal?.some(entry => entry.kind === "failure_hold")) && <div className="p-4"><TaskFailureHolds taskId={taskId} holds={task.holds ?? []}
              onChanged={() => { void fetchTaskDetail(taskId).then(value => { setTask(value); setActionError(""); }, error => setActionError(String(error))); }} /></div>}
            <PipelineTab task={task} runs={taskRuns.runs} onOpenGate={openGate} pinned={focusStep} />
          </>
        )}
        {task && effectiveTab === "room" && <TaskRoomTab key={`${task.task_id}:${runs}`} task={task} filter={roomFilter} role={roomRole} onFilter={onRoomFilter} />}
        {task && effectiveTab === "agents" && (
          <TaskAgentsTab task={task} runs={taskRuns.runs} runsError={taskRuns.error} onAgents={(agents) => setTask((t) => (t ? { ...t, agents } : t))} />
        )}
        {task && effectiveTab === "sessions" && <SessionsTab taskId={taskId} status={task.status} generation={activityGeneration} />}
        {task && effectiveTab === "conversation" && (
          <ConversationTab taskId={taskId} isEmployeeTask={isEmployeeTask} managerId={task.manager_id} />
        )}
      </div>
    </div>
  );
}
