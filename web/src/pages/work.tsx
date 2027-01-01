import { useCallback, useEffect, useLayoutEffect, useRef, useState, type MouseEvent as ReactMouseEvent } from "react";
import { AlertTriangle, Archive, ArrowLeft, Bot, CheckCircle2, ChevronRight, Columns2, Cpu, FileCode2, Layers, ListChecks, Mail, Maximize2, MessagesSquare, Minimize2, Network, OctagonX, PanelLeftOpen, PanelRightClose, PanelRightOpen, Plus, RotateCcw, Sparkles, Terminal, Trash2, Users, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type { MarkdownArtifactRef } from "@/components/markdown";
import { WorkArtifactsCanvas } from "@/components/work-artifacts-canvas";
import { ManagerWorkConversation, PlannerWorkConversation, TaskWorkConversation, type WorkPaneMessage } from "@/components/work-conversation";
import type { ArtifactGroup } from "@/lib/artifacts";
import { WorkAttention } from "@/components/work-attention";
import { WorkCollapsibleSection } from "@/components/work-collapsible-section";
import { formatEmployeeDisplayName } from "@/components/digital-employee-roster-pane";
import {
  channelBadgeLabel,
  createNewAgentSession,
  fetchManagerRoster,
  fetchUnifiedManagerSessions,
  restoreOperatorSession,
  type ManagerRosterItem,
  type UnifiedManagerSession,
} from "@/components/work-agent-sessions";
import { WorkAgentTranscript, taskAgentShortLabel } from "@/components/work-agent-transcript";
import { SessionProjectPicker, resolveSessionKeyForPicker } from "@/components/session-project-picker";
import { ConsensusStatusBadge } from "@/components/consensus-badge";
import { DirectWorkerChatView } from "@/components/direct-worker-chat-view";
import { RunTree } from "@/components/run-tree";
import {
  LiveWorkerPanel,
  LiveWorkerReviewToggle,
  LiveWorkerStateIndicator,
  liveWorkerStateLabel,
} from "@/components/live-worker-panel";
import { WorkDiffViewer } from "@/components/work-diff-viewer";
import {
  setWorkbenchPaletteContext,
  WORKBENCH_OPEN_DIFF_FILE_EVENT,
} from "@/components/command-palette";
import {
  WORKBENCH_FOCUS_PANE_EVENT,
  WORKBENCH_JUMP_DIFF_EVENT,
  WORKBENCH_TOGGLE_DIFF_EVENT,
} from "@/components/workbench-four-pane-shell";
import { WorkFileExplorer } from "@/components/work-file-explorer";
import { WorkGitPrPanel } from "@/components/work-git-pr-panel";
import { WorkLivePreview } from "@/components/work-live-preview";
import { WorkBrainstormModal } from "@/components/work-brainstorm-modal";
import { WorkItemsDrawer } from "@/components/work-items-drawer";
import { BotMailDrawer } from "@/components/bot-mail-drawer";
import { SessionPromptInspectorDrawer } from "@/components/session-prompt-inspector";
import { BotGroupRoomPanel } from "@/components/bot-group-room-panel";
import { WorkQuickSquadModal } from "@/components/work-quick-squad-modal";
import { WorkRoomPanel } from "@/components/work-room-panel";
import {
  readWorkSplitState,
  WorkSplitPane,
  writeWorkSplitState,
  type WorkSplitInspectorTab,
} from "@/components/work-split-pane";
import { WorkTerminalDrawer, buildCliResumeCommand, getDesktopTerminalBridge } from "@/components/work-terminal-drawer";
import { WorkIdeTabBar } from "@/components/work-ide-tab-bar";
import { WorkFleetPulseBar } from "@/components/work-fleet-pulse-bar";
import { WorkChatFindBar, WorkShortcutsHelpDialog } from "@/components/work-chat-find-bar";
import { DesktopApprovalBanner } from "@/components/desktop-approval-banner";
import { WorkList } from "@/components/work-list";
import { isPlainClick } from "@/components/work-row";
import type { ActiveTaskAgentsSnapshot } from "@/components/work-task-agents";
import { WorkSwitcher } from "@/components/work-switcher";
import { WorkChanges } from "@/components/work-changes";
import { WorkGates } from "@/components/work-gates";
import { WorkRequirement } from "@/components/work-requirement";
import { WorkSteps } from "@/components/work-steps";
import { WorkTaskManagerModel, type TaskManagerSnapshot } from "@/components/work-task-manager-model";
import { WorkTaskSandbox } from "@/components/work-task-sandbox";
import { WorkCost } from "@/components/work-cost";
import { WorkControls, type WorkControlResult } from "@/components/work-controls";
import { WorkDraft } from "@/components/work-draft";
import { openWorkGate } from "@/components/work-activity-feed";
import { deleteTask, fetchChatTargets, fetchLlmRecords, fetchTaskDetail, forkOperatorSession, isActiveTask, streamTaskActivity, TaskDetailError, type ChatTargetInfo, type TaskDetail, type UserGate } from "@/lib/api";
import { listLiveWorkers, readLiveWorker, stopLiveWorker, type FleetPulseResponse, type FleetPulseWorker, type LiveWorkerConsensus, type LiveWorkerSummary, type SetLiveWorkerReviewResponse } from "@/lib/api-live-workers";
import { useWorkspaceTabsStore, visiblePaneCapacity, type WorkspaceTabItem, type WorkspaceTabRuntimeState } from "@/lib/workspace-tabs-store";
import { createBotSession } from "@/lib/api-sessions";
import { startRealtimeTopic } from "@/lib/polling";
import { realtimeHub, type LiveWorkerStateEvent } from "@/lib/realtime-hub";
import { callV1, V1Error } from "@/lib/v1";
import { errorText } from "@/lib/use-action";
import { TasksPage, TaskStatusMark } from "@/pages/tasks";
import { WorkItemsPage } from "@/pages/work-items";
import { AutomationsPage } from "@/pages/automations";
import { DashboardPage } from "@/pages/dashboard";
import { ProjectPage } from "@/pages/project";
import { LedgerPage } from "@/pages/ledger";
import { SchedulesPage } from "@/pages/schedules";
import { GatesPage } from "@/pages/gates";
import { AgentHistoryPage } from "@/pages/agent-history";
import { MessageStreamPage } from "@/pages/message-stream";
import { MemoryPage } from "@/pages/memory";
import { IntentsPage } from "@/pages/intents";
import { IncidentsPage } from "@/pages/incidents";
import {
  archiveManagerSession, archiveTask, awaitingTaskWorkspace, fitWorkColumns, isArchivableTaskStatus, isMissingOperation, isUnstartedTask, markSeen, subscribeWorkActivity,
  taskConversationsGet, taskTitle, WORK_LEFT_COLUMN, WORK_RIGHT_COLUMN, workColumnDragMax, workManagerSub,
  workProjectSub, workSelection, workSpecialistSub, workStatusLabel, workStorage, workSubFromHash, workTaskSub, workViewSub,
  type WorkEmbeddedViewPage,
} from "@/lib/work";
import { useWorkLocale } from "@/lib/i18n";
import { getTaskManagerProfile, type TaskManagerProfileView } from "@/lib/task-manager-profile";
import { isGateShown } from "@/lib/gates";
import { useFullScreen } from "@/lib/full-screen";
import { useProjects } from "@/lib/use-projects";
import { formatUsd } from "@/lib/usage";
import { cn } from "@/lib/utils";
import { WorkConversationStateProvider, useWorkConversationStore, workConversationKey } from "@/lib/use-work-conversation-state";
import { detectMacPlatform, getEffectiveBindings, matchesShortcutEvent, SHORTCUTS_CHANGED_EVENT } from "@/lib/shortcuts-registry";
import { isPresenceReadyForAutoAck, WorkNavigationHistory } from "@/lib/work-presence";

const LINK = "text-xs text-primary underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const ICON_BTN = "flex h-7 w-7 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-lg text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-45";
const ICON_BTN_ACTIVE = "bg-accent text-foreground";
const MARK_SEEN_GAP_MS = 5000;
const ENDED_TASK = new Set(["completed", "failed", "cancelled", "stopped"]);
const EMBEDDED_VIEW_LABELS: Record<WorkEmbeddedViewPage, { zh: string; en: string }> = {
  "work-items": { zh: "工作项", en: "Work Items" },
  automations: { zh: "自动化", en: "Automations" },
  tasks: { zh: "任务", en: "Tasks" },
  ledger: { zh: "账本", en: "Ledger" },
  schedules: { zh: "定时任务", en: "Schedules" },
  gates: { zh: "审批关卡", en: "User Gates" },
  history: { zh: "执行历史", en: "History" },
  dashboard: { zh: "概览", en: "Overview" },
  messages: { zh: "消息流", en: "Messages" },
  memory: { zh: "记忆", en: "Memory" },
  intents: { zh: "意图", en: "Intents" },
  incidents: { zh: "故障", en: "Incidents" },
};

function profileSnapshotFrom(view: TaskManagerProfileView): TaskManagerSnapshot {
  const effectiveName = view.choices.find(choice => choice.profile_id === view.effective.profile_id)?.label
    ?? view.effective.profile_id;
  return {
    choices: view.choices.map(choice => ({
      profile_id: choice.profile_id,
      name: choice.label,
      model: choice.model,
      runtime: choice.runtime,
      provider: "",
      source: "",
    })),
    effective: {
      profile_id: view.effective.profile_id,
      name: effectiveName,
      model: view.effective.model,
      runtime: view.effective.runtime,
      provider: view.effective.provider,
      source: view.source,
    },
    inherit: true,
    selectedProfileId: view.override_profile_id,
    warnings: view.warnings ?? [],
  };
}

/** Next generation for one task's shared detail. A late result from an older number is dropped. */
function takeDetailEpoch(epochs: Map<string, number>, id: string): number {
  const next = (epochs.get(id) ?? 0) + 1;
  epochs.set(id, next);
  return next;
}

function detailEpochOf(epochs: Map<string, number>, id: string): number {
  return epochs.get(id) ?? 0;
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  return Boolean(
    target.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"]'),
  );
}

function isTerminalElement(target: EventTarget | null): boolean {
  return target instanceof Element && Boolean(target.closest(".xterm, [data-terminal-tab-pane]"));
}

function isEditableOrTerminal(target: EventTarget | null): boolean {
  return isEditableElement(target) || isTerminalElement(target);
}

function isNonConversationFocused(target: EventTarget | null): boolean {
  if (!(target instanceof Element)) return false;
  return Boolean(
    target.closest(
      ".xterm, [data-terminal-tab-pane], [data-diff-viewer], [data-code-editor-shell], [data-work-split-right], [data-work-split-third]",
    ),
  );
}

/** Collect visible Work list navigation targets (`sub` strings) in exact top-to-bottom visual order. */
function collectVisibleWorkNavSubs(listRoot: HTMLElement | null): string[] {
  if (!listRoot) return [];
  const nodes = listRoot.querySelectorAll<HTMLElement>(
    'button[data-session-id], [data-task-session-id], a[href^="#work/task/"], a[href^="#work/manager"]',
  );
  const subs: string[] = [];
  const seenSubs = new Set<string>();
  for (const el of nodes) {
    if (el.closest("[hidden]") && el.closest("[hidden]") !== listRoot) continue;
    if (el.closest("[data-task-agents-tree]")) continue;
    let candidate: string | null = null;
    if (el.tagName === "BUTTON" && el.dataset.sessionId) {
      candidate = workManagerSub(el.dataset.originManagerId || "manager", el.dataset.sessionId);
    } else if (el.dataset.taskSessionId) {
      candidate = workTaskSub(el.dataset.taskSessionId);
    } else if (el.tagName === "A") {
      const href = el.getAttribute("href");
      if (href) candidate = workSubFromHash(href);
    }
    if (!candidate || seenSubs.has(candidate)) continue;
    seenSubs.add(candidate);
    subs.push(candidate);
  }
  return subs;
}

const THREE_COLUMNS = "(min-width: 1100px)";
const LIST_IN_FLOW = "(min-width: 640px)";
type Drawer = "list" | "detail";
const FOCUSABLE = "button:not(:disabled), a[href], summary";

function useMedia(query: string): boolean {
  const [matches, setMatches] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const media = window.matchMedia(query);
    const onChange = () => setMatches(media.matches);
    onChange();
    media.addEventListener("change", onChange);
    return () => media.removeEventListener("change", onChange);
  }, [query]);
  return matches;
}

function WorkFullScreenButton({ full, onToggle }: { full: boolean; onToggle: () => void }) {
  const { tx } = useWorkLocale();
  return (
    <button
      type="button"
      onClick={onToggle}
      // Keep textarea focus and active IME composition undisturbed when toggled with a pointer.
      onMouseDown={(event) => event.preventDefault()}
      aria-label={full ? tx("退出全屏", "Exit full screen") : tx("全屏显示对话", "Full screen conversation")}
      title={full ? tx("退出全屏 (Esc)", "Exit full screen (Esc)") : tx("全屏显示对话", "Full screen conversation")}
      aria-pressed={full}
      className={cn(ICON_BTN, full && ICON_BTN_ACTIVE)}
    >
      {full ? (
        <Minimize2 className="h-4 w-4" aria-hidden="true" />
      ) : (
        <Maximize2 className="h-4 w-4" aria-hidden="true" />
      )}
    </button>
  );
}

function rootRem(): number {
  const size = Number.parseFloat(getComputedStyle(document.documentElement).fontSize);
  return Number.isFinite(size) && size > 0 ? size : 16;
}

function trapTab(event: { key: string; shiftKey: boolean; preventDefault: () => void }, root: HTMLElement | null) {
  if (event.key !== "Tab" || !root) return;
  const items = [...root.querySelectorAll<HTMLElement>(FOCUSABLE)];
  const first = items[0];
  const last = items[items.length - 1];
  if (!first || !last) return;
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
}

/** A vertical drag handle. `edge` "left" grows the left column as the pointer moves right. */
function ColumnHandle({ label, edge, value, min, max, onChange }: {
  label: string; edge: "left" | "right"; value: number; min: number; max: number;
  onChange: (next: number) => void;
}) {
  const drag = useRef<{ x: number; value: number; pointer: number } | null>(null);
  const sign = edge === "left" ? 1 : -1;
  const moveTo = (clientX: number, startX: number, startValue: number) => {
    onChange(Math.min(max, Math.max(min, startValue + sign * ((clientX - startX) / rootRem()))));
  };
  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={label}
      aria-valuemin={min}
      aria-valuemax={max}
      aria-valuenow={Math.round(value * 10) / 10}
      tabIndex={0}
      onPointerDown={event => {
        if (event.button !== 0) return;
        event.preventDefault();
        drag.current = { x: event.clientX, value, pointer: event.pointerId };
        try { event.currentTarget.setPointerCapture?.(event.pointerId); } catch { /* The handle still tracks pointermove when capture is missing. */ }
      }}
      onPointerMove={event => {
        const start = drag.current;
        if (!start || event.pointerId !== start.pointer) return;
        moveTo(event.clientX, start.x, start.value);
      }}
      onPointerUp={event => { if (drag.current?.pointer === event.pointerId) drag.current = null; }}
      onKeyDown={event => {
        if (event.key === "ArrowLeft") { event.preventDefault(); onChange(Math.min(max, Math.max(min, value - sign))); }
        else if (event.key === "ArrowRight") { event.preventDefault(); onChange(Math.min(max, Math.max(min, value + sign))); }
        else if (event.key === "Home") { event.preventDefault(); onChange(min); }
        else if (event.key === "End") { event.preventDefault(); onChange(max); }
      }}
      className="w-1.5 shrink-0 cursor-col-resize touch-none bg-transparent transition-colors hover:bg-primary/25 focus-visible:bg-primary/35 focus-visible:outline-none"
    />
  );
}

function WorkSecondaryPane({
  tab,
  globalMode,
  onFocusTab,
  onCloseTab,
}: {
  tab: WorkspaceTabItem;
  globalMode: "task" | "planner" | null;
  onFocusTab: (tab: WorkspaceTabItem) => void;
  onCloseTab: (tabId: string) => void;
}) {
  const { tx } = useWorkLocale();
  const parsed = workSelection(tab.sub) ?? { kind: "manager" as const };
  const secTaskId = parsed.kind === "task" ? parsed.taskId : "";
  const secAgentId = parsed.kind === "task" ? parsed.agentId : undefined;
  const secLiveDispatchId =
    secAgentId && secAgentId.startsWith("live-") && secAgentId.length > "live-".length
      ? secAgentId.slice("live-".length)
      : null;

  const [secTask, setSecTask] = useState<TaskDetail | null>(null);
  const [secWorker, setSecWorker] = useState<LiveWorkerSummary | null>(null);
  const [secLoading, setSecLoading] = useState(false);
  const [secError, setSecError] = useState<string | null>(null);
  const [secRetry, setSecRetry] = useState(0);

  useEffect(() => {
    if (!secTaskId) {
      setSecTask(null);
      setSecWorker(null);
      setSecError(null);
      return;
    }
    const ctrl = new AbortController();
    let alive = true;
    setSecLoading(true);
    setSecError(null);
    Promise.allSettled([
      fetchTaskDetail(secTaskId, ctrl.signal),
      secLiveDispatchId
        ? readLiveWorker(secLiveDispatchId, { limit: 30, signal: ctrl.signal })
            .then((r) => r?.worker ?? null)
        : Promise.resolve(null),
    ])
      .then(([taskRes, workerRes]) => {
        if (!alive || ctrl.signal.aborted) return;
        const resolvedTask = taskRes.status === "fulfilled" ? taskRes.value : null;
        const resolvedWorker = workerRes.status === "fulfilled" ? workerRes.value : null;
        setSecTask(resolvedTask);
        setSecWorker(resolvedWorker);
        if (secLiveDispatchId && workerRes.status === "rejected") {
          setSecError(errorText(workerRes.reason));
        } else if (!resolvedTask && taskRes.status === "rejected") {
          setSecError(errorText(taskRes.reason));
        }
      })
      .finally(() => {
        if (alive && !ctrl.signal.aborted) setSecLoading(false);
      });
    return () => {
      alive = false;
      ctrl.abort();
    };
  }, [secTaskId, secLiveDispatchId, secRetry]);

  return (
    <section
      data-work-ide-pane={tab.id}
      aria-label={tab.title}
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-background"
    >
      <div className="flex min-h-9 shrink-0 items-center justify-between gap-2 border-b border-border/70 bg-muted/20 px-2.5 py-0.5 pointer-coarse:min-h-12">
        <button
          type="button"
          onClick={() => onFocusTab(tab)}
          title={tx("聚焦到主窗格", "Focus in primary pane")}
          className="flex min-w-0 items-center gap-1.5 rounded px-1 py-0.5 text-left text-xs font-medium text-foreground transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
        >
          <span
            aria-hidden="true"
            className={cn(
              "h-1.5 w-1.5 shrink-0 rounded-full",
              tab.runtimeState === "working"
                ? "bg-success motion-safe:animate-pulse"
                : tab.runtimeState === "needs_you"
                  ? "bg-warning"
                  : "bg-muted-foreground/45",
            )}
          />
          <span className="truncate">{tab.title}</span>
        </button>
        <div className="flex shrink-0 items-center gap-1">
          <button
            type="button"
            data-ide-pane-focus={tab.id}
            onClick={() => onFocusTab(tab)}
            className="rounded px-1.5 py-0.5 text-[11px] text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
          >
            {tx("主窗", "Focus")}
          </button>
          <button
            type="button"
            data-ide-pane-close={tab.id}
            aria-label={tx(`关闭标签 ${tab.title}`, `Close tab ${tab.title}`)}
            title={tx("关闭标签", "Close tab")}
            onClick={() => onCloseTab(tab.id)}
            className="flex h-6 w-6 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11 pointer-coarse:min-w-11"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      </div>
      <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {parsed.kind === "manager" ? (
          <ManagerWorkConversation
            managerId={parsed.managerId || "manager"}
            sessionId={parsed.sessionId}
          />
        ) : parsed.kind === "task" && secLiveDispatchId && secWorker ? (
          <LiveWorkerPanel
            taskId={secTaskId}
            worker={secWorker}
            projectId={secTask?.project_id ?? tab.projectId ?? null}
            onWorkerUpdated={setSecWorker}
          />
        ) : parsed.kind === "task" && secTask ? (
          secTask.coordinator_mode === "employee" || globalMode === "task" ? (
            <TaskWorkConversation taskId={secTaskId} detail={secTask} task={secTask} />
          ) : (
            <PlannerWorkConversation taskId={secTaskId} detail={secTask} task={secTask} />
          )
        ) : secLoading ? (
          <div className="flex flex-1 items-center justify-center p-4 text-xs text-muted-foreground">
            {tx("正在加载窗格…", "Loading pane…")}
          </div>
        ) : secError ? (
          <div role="alert" className="flex flex-1 flex-col items-center justify-center gap-2 p-4 text-center text-xs text-destructive">
            <span className="max-w-sm [overflow-wrap:anywhere]">{secError}</span>
            <div className="flex items-center gap-2">
              <Button type="button" variant="outline" size="sm" onClick={() => setSecRetry((n) => n + 1)}>
                {tx("重试", "Retry")}
              </Button>
              <Button type="button" variant="outline" size="sm" onClick={() => onFocusTab(tab)}>
                {tx("在主窗格打开", "Open in primary pane")}
              </Button>
            </div>
          </div>
        ) : (
          <div className="flex flex-1 flex-col items-center justify-center gap-2 p-4 text-center text-xs text-muted-foreground">
            <span className="font-medium text-foreground">{tab.title}</span>
            <span>{tx("此视图仅支持在主窗格完整显示", "This view opens in the primary pane")}</span>
            <Button type="button" variant="outline" size="sm" onClick={() => onFocusTab(tab)}>
              {tx("在主窗格打开", "Open in primary pane")}
            </Button>
          </div>
        )}
      </div>
    </section>
  );
}

/** Centre shows the Digital Employee, or the selected task. Task conversations on uses the task thread; off keeps the Planner. */
export function WorkPage({
  sub, onNavigate, onOpenProject, onFullScreenChange, commandPaletteManaged = false,
}: {
  sub: string;
  onNavigate: (sub: string, replace?: boolean) => void;
  onOpenProject?: (projectId: string) => void;
  onFullScreenChange?: (full: boolean) => void;
  commandPaletteManaged?: boolean;
}) {
  return (
    <WorkConversationStateProvider>
      <WorkPageContent
        sub={sub}
        onNavigate={onNavigate}
        onOpenProject={onOpenProject}
        onFullScreenChange={onFullScreenChange}
        commandPaletteManaged={commandPaletteManaged}
      />
    </WorkConversationStateProvider>
  );
}

export function filterLegacyStepAgents(
  targets: ChatTargetInfo[],
  isEmployeeMode: boolean,
  hasHistoricalSteps: boolean,
): ChatTargetInfo[] {
  if (isEmployeeMode && !hasHistoricalSteps) return [];
  return targets.filter(
    (t) => (t.kind === "worker" || t.kind === "reviewer") && !t.id.startsWith("live-lw-"),
  );
}

function WorkPageContent({
  sub,
  onNavigate,
  onOpenProject,
  onFullScreenChange,
  commandPaletteManaged,
}: {
  sub: string;
  onNavigate: (sub: string, replace?: boolean) => void;
  onOpenProject?: (projectId: string) => void;
  onFullScreenChange?: (full: boolean) => void;
  commandPaletteManaged: boolean;
}) {
  const { locale, tx } = useWorkLocale();
  const conversations = useWorkConversationStore();
  const { projects } = useProjects();
  const projectMentions = (projects ?? []).map((p) => ({
    id: `project:${p.project_id}`,
    label: p.name,
    insertText: `@${p.name}`,
    description: p.work_dir || tx("项目", "Project"),
  }));
  const [detail, setDetail] = useState<{ id: string; task?: TaskDetail; error?: string; missing?: boolean }>({ id: "" });
  const [retry, setRetry] = useState(0);
  const [switcher, setSwitcher] = useState(false);
  const [quickSquadOpen, setQuickSquadOpen] = useState(false);
  const [brainstormOpen, setBrainstormOpen] = useState(false);
  const [workItemsOpen, setWorkItemsOpen] = useState(false);
  const [botMailOpen, setBotMailOpen] = useState(false);
  const [promptInspectorOpen, setPromptInspectorOpen] = useState(false);
  const [botMailThreadId, setBotMailThreadId] = useState<string | null>(null);
  const [botRoomsOpen, setBotRoomsOpen] = useState(false);
  const [botRoomId, setBotRoomId] = useState<string | null>(null);

  useEffect(() => {
    const onOpenWorkItems = () => setWorkItemsOpen(true);
    const onOpenBotMail = (event: Event) => {
      const detail = (event as CustomEvent<{ threadId?: string }>).detail;
      setBotMailThreadId(detail?.threadId ?? null);
      setBotMailOpen(true);
    };
    const onOpenBotRooms = (event: Event) => {
      const detail = (event as CustomEvent<{ roomId?: string }>).detail;
      setBotRoomId(detail?.roomId ?? null);
      setBotRoomsOpen(true);
    };
    window.addEventListener("looper:open-work-items", onOpenWorkItems);
    window.addEventListener("looper:open-bot-mail", onOpenBotMail);
    window.addEventListener("looper:open-bot-rooms", onOpenBotRooms);
    return () => {
      window.removeEventListener("looper:open-work-items", onOpenWorkItems);
      window.removeEventListener("looper:open-bot-mail", onOpenBotMail);
      window.removeEventListener("looper:open-bot-rooms", onOpenBotRooms);
    };
  }, []);
  const [finder, setFinder] = useState(true);
  const [drawers, setDrawers] = useState<Drawer[]>([]);
  const [leftPref, setLeftPref] = useState(() => workStorage.colLeft());
  const [rightPref, setRightPref] = useState(() => workStorage.colRight());
  const [leftCollapsed, setLeftCollapsed] = useState(() => workStorage.leftCollapsed());
  const [rightCollapsed, setRightCollapsed] = useState(() => workStorage.rightCollapsed());
  const [attentionCollapsed, setAttentionCollapsed] = useState(() => workStorage.attentionCollapsed());
  const [sessionRefreshToken, setSessionRefreshToken] = useState(0);
  const [taskRefreshToken, setTaskRefreshToken] = useState(0);
  const [draftActionBusy, setDraftActionBusy] = useState<"archive" | "delete" | null>(null);
  const [confirmingHeaderDelete, setConfirmingHeaderDelete] = useState(false);
  const [draftActionError, setDraftActionError] = useState<string | null>(null);
  const [managerRoster, setManagerRoster] = useState<ManagerRosterItem[]>([]);
  const [activeSessions, setActiveSessions] = useState<UnifiedManagerSession[]>([]);
  const [creatingSession, setCreatingSession] = useState(false);
  const [restoringSession, setRestoringSession] = useState(false);
  const [archivingSession, setArchivingSession] = useState(false);
  const [sessionActionError, setSessionActionError] = useState<string | null>(null);
  const [taskAgents, setTaskAgents] = useState<ChatTargetInfo[]>([]);
  const [liveWorkers, setLiveWorkers] = useState<LiveWorkerSummary[]>([]);
  const [liveWorkersConsensus, setLiveWorkersConsensus] = useState<LiveWorkerConsensus | null>(null);
  const [liveWorkersCoordinatorMode, setLiveWorkersCoordinatorMode] = useState<"employee" | "planner" | null>(null);
  const [liveWorkersReviewEnabled, setLiveWorkersReviewEnabled] = useState(false);
  const [liveWorkersGlobalReviewEnabled, setLiveWorkersGlobalReviewEnabled] = useState(false);
  const [selectedLiveWorkerId, setSelectedLiveWorkerId] = useState<string | null>(null);
  const [liveWorkersRefreshToken, setLiveWorkersRefreshToken] = useState(0);
  const [releasingIdleWorkers, setReleasingIdleWorkers] = useState(false);
  const [liveWorkersNotice, setLiveWorkersNotice] = useState<string | null>(null);
  const [liveWorkersError, setLiveWorkersError] = useState<string | null>(null);
  const pendingLiveWorkerRef = useRef<{ taskId: string; worker: LiveWorkerSummary } | null>(null);
  const [taskCenterTab, setTaskCenterTab] = useState<"conversation" | WorkSplitInspectorTab>("conversation");
  const [splitOpen, setSplitOpen] = useState(false);
  const [splitTab, setSplitTab] = useState<WorkSplitInspectorTab>("files");
  const [diffFocusPath, setDiffFocusPath] = useState<string | null>(null);
  const [taskArtifacts, setTaskArtifacts] = useState<ArtifactGroup[]>([]);
  const [focusedTaskArtifact, setFocusedTaskArtifact] = useState<{ id: string; version?: number } | null>(null);
  const [managerArtifacts, setManagerArtifacts] = useState<ArtifactGroup[]>([]);
  const [managerArtifactsOpen, setManagerArtifactsOpen] = useState(false);
  const [focusedManagerArtifact, setFocusedManagerArtifact] = useState<{ id: string; version?: number } | null>(null);
  const [terminalOpen, setTerminalOpen] = useState(false);
  const [taskResumeCommand, setTaskResumeCommand] = useState<string | null>(null);
  const [forkingSession, setForkingSession] = useState(false);
  const hasDesktopTerminal = Boolean(getDesktopTerminalBridge());
  const [viewportPx, setViewportPx] = useState(() => window.innerWidth);
  const [draftControlId, setDraftControlId] = useState("");
  const [draftSaving, setDraftSaving] = useState(false);
  const [controlBusy, setControlBusy] = useState(false);
  const onControlResult = useCallback((result: WorkControlResult) => {
    setControlBusy(["requesting", "accepted", "error"].includes(result.phase));
  }, []);
  const [gateTarget, setGateTarget] = useState<{ taskId: string; step: string } | null>(null);
  const [gateError, setGateError] = useState("");
  const conversation = useRef<HTMLDivElement>(null);
  const conversationColumn = useRef<HTMLDivElement>(null);
  const [full, toggleFull] = useFullScreen(conversationColumn);
  const isFull = full !== "off";
  const preFullScroll = useRef<{ top: number; atBottom: boolean } | null>(null);
  const prevFull = useRef(full);
  const handleToggleFull = useCallback(() => {
    if (!isFull) {
      setDrawers([]);
      const scroller = conversationColumn.current?.querySelector<HTMLElement>('[aria-label="对话历史"]');
      if (scroller) {
        const scrollable = scroller.scrollHeight > scroller.clientHeight;
        const atBottom = scrollable && scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 24;
        preFullScroll.current = { top: scroller.scrollTop, atBottom };
      } else {
        preFullScroll.current = null;
      }
    }
    toggleFull();
  }, [isFull, toggleFull]);
  useEffect(() => {
    onFullScreenChange?.(isFull);
  }, [isFull, onFullScreenChange]);
  useEffect(() => () => { onFullScreenChange?.(false); }, [onFullScreenChange]);
  useLayoutEffect(() => {
    if (prevFull.current !== "off" && full === "off") {
      const saved = preFullScroll.current;
      preFullScroll.current = null;
      const scroller = conversationColumn.current?.querySelector<HTMLElement>('[aria-label="对话历史"]');
      if (scroller && saved) {
        scroller.scrollTop = saved.atBottom ? scroller.scrollHeight : saved.top;
        scroller.dispatchEvent(new Event("scroll"));
      }
    }
    prevFull.current = full;
  }, [full]);
  const panelRef = useRef<HTMLElement>(null);
  const listRef = useRef<HTMLElement>(null);
  const panelOpener = useRef<HTMLButtonElement>(null);
  const listOpener = useRef<HTMLButtonElement>(null);
  const pendingRestore = useRef<Drawer | null>(null);
  const opener = useRef<HTMLElement | null>(null);
  const seen = useRef("");
  const lastActivityAtRef = useRef(Date.now());
  const desktopAwayRef = useRef(false);
  const pendingSeenRef = useRef<{ id: string; seq: number } | null>(null);
  const canAutoAckNow = useCallback((): boolean => {
    return isPresenceReadyForAutoAck({
      visibilityState: document.visibilityState,
      hasFocus: typeof document.hasFocus === "function" ? document.hasFocus() : true,
      desktopAway: desktopAwayRef.current,
      lastActivityAtMs: lastActivityAtRef.current,
      nowMs: Date.now(),
    });
  }, []);
  const rememberSeen = useCallback((id: string, seq: number) => {
    const previous = seen.current.startsWith(`${id}:`) ? Number(seen.current.slice(id.length + 1)) : -1;
    if (!(seq > previous)) return;
    if (!canAutoAckNow()) {
      const existing = pendingSeenRef.current;
      pendingSeenRef.current = existing && existing.id === id
        ? { id, seq: Math.max(existing.seq, seq) }
        : { id, seq };
      return;
    }
    if (pendingSeenRef.current?.id === id && pendingSeenRef.current.seq <= seq) {
      pendingSeenRef.current = null;
    }
    seen.current = `${id}:${seq}`;
    markSeen(id, seq).catch((err: unknown) => console.error(err));
  }, [canAutoAckNow]);
  const [chatFindOpen, setChatFindOpen] = useState(false);
  const [chatFindFocusNonce, setChatFindFocusNonce] = useState(0);
  const [shortcutsHelpOpen, setShortcutsHelpOpen] = useState(false);
  const taskConversationPaneRef = useRef<HTMLDivElement>(null);
  const navHistoryRef = useRef(new WorkNavigationHistory());
  const navigatingFromHistoryRef = useRef(false);
  const restored = useRef(false);
  const onFinder = useCallback((available: boolean) => setFinder(available), []);
  const threeColumns = useMedia(THREE_COLUMNS);
  const listInFlow = useMedia(LIST_IN_FLOW);
  useEffect(() => {
    const read = () => setViewportPx(window.innerWidth);
    window.addEventListener("resize", read);
    return () => window.removeEventListener("resize", read);
  }, []);
  const detailOpen = !threeColumns && drawers.includes("detail");
  const listOpen = !listInFlow && drawers.includes("list");
  const topDrawer = drawers.filter(item => (item === "list" ? listOpen : detailOpen)).at(-1) ?? null;

  // A bare #work restores the last selection. #work/manager, #work/task/… and #work/project/… win over storage.
  useEffect(() => {
    if (sub !== "" || restored.current) return;
    restored.current = true;
    const saved = workStorage.selection();
    if (saved && saved !== "manager") {
      if (saved.startsWith("manager/") || saved.startsWith("task/") || saved.startsWith("project/")) onNavigate(saved, true);
      else onNavigate(`task/${encodeURIComponent(saved)}`, true);
    } else if (saved === "manager") onNavigate("manager", true);
  }, [sub, onNavigate]);

  const explicit = workSelection(sub);
  const selection = explicit ?? { kind: "manager" as const };
  const activeManagerId = selection.kind === "manager" ? (selection.managerId || "manager") : "manager";
  const activeManagerSessionId = selection.kind === "manager"
    ? (selection.sessionId || workStorage.managerSession(activeManagerId) || undefined)
    : undefined;
  const taskId = selection.kind === "task" ? selection.taskId : "";
  const selectedTaskAgentId = selection.kind === "task" ? selection.agentId : undefined;
  const [globalMode, setGlobalMode] = useState<"task" | "planner" | null>(null);
  useEffect(() => {
    const ctrl = new AbortController();
    let alive = true;
    taskConversationsGet(ctrl.signal).then((result) => {
      // The task thread needs work mode and the task Manager's own switch; anything else keeps the Planner.
      const answers = result.enabled === true && result.manager_answers === true;
      if (alive) setGlobalMode(answers ? "task" : "planner");
    }).catch(() => {
      if (alive) setGlobalMode("planner");
    });
    return () => { alive = false; ctrl.abort(); };
  }, []);
  const cacheKey = workConversationKey({ kind: "planner", taskId });
  const candidate = detail.id === taskId && detail.task ? detail.task : conversations.cached(cacheKey)?.task;
  const selected = candidate?.task_id === taskId ? candidate : undefined;
  // Keep the same control owner through Start readback so its confirmed result survives the transition.
  const draftControls = isUnstartedTask(selected?.status) || draftControlId === taskId;
  useEffect(() => {
    if (isUnstartedTask(selected?.status)) setDraftControlId(taskId);
  }, [taskId, selected?.status]);
  useEffect(() => {
    setControlBusy(false);
    setDraftSaving(false);
    setDraftActionBusy(null);
    setConfirmingHeaderDelete(false);
    setDraftActionError(null);
    setTaskCenterTab("conversation");
    const persisted = readWorkSplitState(taskId);
    setSplitOpen(persisted.open);
    setSplitTab(persisted.tab);
    setDiffFocusPath(null);
    setTaskArtifacts([]);
    setFocusedTaskArtifact(null);
    setChatFindOpen(false);
    if (pendingSeenRef.current && pendingSeenRef.current.id !== taskId) {
      pendingSeenRef.current = null;
    }
    const pending = pendingLiveWorkerRef.current;
    const urlLiveDispatchId =
      selectedTaskAgentId
      && selectedTaskAgentId.startsWith("live-")
      && selectedTaskAgentId.length > "live-".length
        ? selectedTaskAgentId.slice("live-".length)
        : null;
    if (pending && pending.taskId === taskId) {
      pendingLiveWorkerRef.current = null;
      setSelectedLiveWorkerId(pending.worker.dispatch_id);
      setLiveWorkers([pending.worker]);
      setLiveWorkersCoordinatorMode("employee");
    } else if (urlLiveDispatchId) {
      setSelectedLiveWorkerId(urlLiveDispatchId);
      setLiveWorkers([]);
      setLiveWorkersConsensus(null);
      setLiveWorkersCoordinatorMode("employee");
      setLiveWorkersReviewEnabled(false);
      setLiveWorkersGlobalReviewEnabled(false);
    } else {
      setSelectedLiveWorkerId(null);
      setLiveWorkers([]);
      setLiveWorkersConsensus(null);
      setLiveWorkersCoordinatorMode(null);
      setLiveWorkersReviewEnabled(false);
      setLiveWorkersGlobalReviewEnabled(false);
    }
    setLiveWorkersNotice(null);
    setLiveWorkersError(null);
  }, [taskId]);
  useEffect(() => {
    setManagerArtifacts([]);
    setFocusedManagerArtifact(null);
    setManagerArtifactsOpen(false);
  }, [activeManagerId, activeManagerSessionId]);
  useEffect(() => {
    setDrawers(stack => {
      const next = stack.filter(item => (item === "list" ? !listInFlow : !threeColumns));
      return next.length === stack.length ? stack : next;
    });
  }, [listInFlow, threeColumns]);
  useEffect(() => { setDrawers([]); setGateError(""); setGateTarget(null); }, [taskId]);
  useEffect(() => {
    const top = drawers.filter(item => (item === "list" ? !listInFlow : !threeColumns)).at(-1) ?? null;
    const pending = pendingRestore.current;
    if (pending && pending !== top) {
      pendingRestore.current = null;
      const button = pending === "detail" ? panelOpener.current : listOpener.current;
      if (button && !button.closest("[inert]")) { button.focus(); return; }
    }
    const root = top === "detail" ? panelRef.current : top === "list" ? listRef.current : null;
    root?.querySelector<HTMLButtonElement>("button")?.focus();
  }, [drawers, listInFlow, threeColumns]);
  // Dismiss the detail drawer before scrolling/focusing the one conversation owner.
  useEffect(() => {
    if (!gateTarget || detailOpen) return;
    if (gateTarget.taskId === taskId && selected?.task_id === taskId) {
      const gate = selected.gates?.find(gate => gate.step === gateTarget.step);
      const located = gate && isGateShown(gate) && conversation.current && openWorkGate(gateTarget.step, conversation.current);
      setGateError(located ? "" : gate && !isGateShown(gate)
        ? tx("此状态没有对话卡片，无法定位", "No conversation card for this gate state")
        : tx("关卡已更新，请刷新", "Gate has changed; please refresh"));
      if (!located && !threeColumns) panelOpener.current?.focus();
    }
    setGateTarget(null);
  }, [gateTarget, detailOpen, selected, taskId, threeColumns]);
  const openDrawer = useCallback((which: Drawer) => {
    setDrawers(stack => [...stack.filter(item => item !== which), which]);
  }, []);
  const closeDrawer = useCallback((which: Drawer) => {
    pendingRestore.current = which;
    setDrawers(stack => stack.filter(item => item !== which));
  }, []);
  const openGate = useCallback((step: string) => {
    setDrawers(stack => stack.filter(item => item !== "detail"));
    setGateTarget({ taskId, step });
  }, [taskId]);
  // One generation per task, shared by the initial read, the requirement readback, the poll and a gate update.
  const detailEpoch = useRef(new Map<string, number>());
  const selectionRef = useRef(taskId);
  selectionRef.current = taskId;
  const pageLive = useRef(true);
  useEffect(() => {
    pageLive.current = true;
    return () => { pageLive.current = false; };
  }, []);
  // Gate replies already return the new gate. Update the one shared detail without remounting its editor.
  const onGateChanged = useCallback((gate: UserGate) => {
    if (!pageLive.current || !taskId || selectionRef.current !== taskId) return;
    const current = conversations.cached(cacheKey)?.task;
    if (!current || current.task_id !== taskId) return;
    takeDetailEpoch(detailEpoch.current, taskId);
    const task = { ...current, gates: current.gates?.map(item => item.step_id === gate.step_id ? gate : item) };
    conversations.cache(cacheKey, { task });
    setDetail(current => current.id === taskId ? { ...current, task } : current);
  }, [taskId, conversations, cacheKey]);
  // Requirement edits read this task back through the shared detail. A newer read, another task, or a page that has gone, is dropped.
  const refreshDetail = useCallback(async (signal?: AbortSignal) => {
    const id = taskId;
    if (!pageLive.current || !id || selectionRef.current !== id) return;
    const token = takeDetailEpoch(detailEpoch.current, id);
    const task = await (signal ? fetchTaskDetail(id, signal) : fetchTaskDetail(id));
    if (signal?.aborted || !pageLive.current || selectionRef.current !== id || detailEpochOf(detailEpoch.current, id) !== token) return;
    if (task.task_id !== id) throw new Error(tx("任务详情与当前任务不匹配，请刷新", "Task details do not match current task; please refresh"));
    conversations.cache(workConversationKey({ kind: "planner", taskId: id }), { task });
    setDetail(current => (
      current.id === id && detailEpochOf(detailEpoch.current, id) === token ? { id, task } : current
    ));
    return task;
  }, [taskId, conversations]);
  const active = !!selected && isActiveTask(selected);
  useEffect(() => {
    if (!taskId || !active) return;
    // One shared reader observes gates opened/closed by the Planner, not one poller per feed row.
    return startRealtimeTopic(["task.changed", "gate.changed", "task.activity"], async signal => {
      const revision = takeDetailEpoch(detailEpoch.current, taskId);
      try {
        const task = await fetchTaskDetail(taskId, signal);
        if (signal.aborted || detailEpochOf(detailEpoch.current, taskId) !== revision) return;
        if (task.task_id !== taskId) throw new Error(tx("任务详情与当前任务不匹配，请刷新", "Task details do not match current task; please refresh"));
        conversations.cache(cacheKey, { task });
        setDetail(current => (
          current.id === taskId && detailEpochOf(detailEpoch.current, taskId) === revision ? { id: taskId, task } : current
        ));
        return !isActiveTask(task);
      } catch (err) {
        if (!signal.aborted && detailEpochOf(detailEpoch.current, taskId) === revision)
          setDetail(current => current.id === taskId ? { ...current, error: errorText(err) } : current);
      }
    }, {
      fallbackPollMs: 2000,
      filter: (_topic, data) => !data.task_id || data.task_id === taskId,
    });
  }, [taskId, active]);
  useEffect(() => {
    if (!taskId) return;
    const ctrl = new AbortController();
    // This read takes the task's next generation. A newer poll, gate update or requirement readback drops it.
    const token = takeDetailEpoch(detailEpoch.current, taskId);
    setDetail({ id: taskId, task: conversations.cached(cacheKey)?.task });
    // Read the latest event, not the first forward page (which can be over 1,000 events behind).
    Promise.all([
      fetchTaskDetail(taskId, ctrl.signal),
      callV1<{ activity: { seq: number }[] }>("/api/v1/tasks/activity", { task_id: taskId, limit: 1 }, { signal: ctrl.signal }),
    ]).then(([task, activity]) => {
      if (ctrl.signal.aborted) return;
      if (task.task_id !== taskId) throw new Error(tx("任务详情与当前任务不匹配，请刷新", "Task details do not match current task; please refresh"));
      if ("status" in activity) throw new Error("Task activity is unavailable");
      const seq = Math.max(0, ...activity.activity.map(event => event.seq));
      rememberSeen(taskId, seq);
      if (detailEpochOf(detailEpoch.current, taskId) !== token) return;
      setDetail({ id: taskId, task });
      conversations.cache(cacheKey, { task });
    }).catch((err: unknown) => {
      if (ctrl.signal.aborted || detailEpochOf(detailEpoch.current, taskId) !== token) return;
      setDetail(current => ({ id: taskId, task: current.id === taskId ? current.task : undefined,
        missing: (err instanceof TaskDetailError || err instanceof V1Error) && err.status === 404 && !isMissingOperation(err), error: errorText(err) }));
    });
    return () => ctrl.abort();
  }, [taskId, retry, rememberSeen]);
  const taskOpen = detail.id === taskId && Boolean(detail.task);
  const taskEnded = ENDED_TASK.has(selected?.status ?? "");
  // Mark seen again only when a newer event arrives, at most once per gap. No read while the page is
  // hidden or the task has ended. An active task's feed already has the live stream; other open tasks
  // follow that same stream here so a quiet page does not keep asking.
  useEffect(() => {
    if (!taskId || !taskOpen || taskEnded) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopStream: (() => void) | undefined;
    let latest = -1;
    let markedAt = Date.now();
    const hidden = () => document.visibilityState === "hidden";
    const marked = () => seen.current.startsWith(`${taskId}:`) ? Number(seen.current.slice(taskId.length + 1)) : -1;
    const clearTimer = () => { clearTimeout(timer); timer = undefined; };
    const arm = () => {
      if (stopped || hidden() || !(latest > marked())) return;
      const wait = MARK_SEEN_GAP_MS - (Date.now() - markedAt);
      if (wait <= 0) {
        clearTimer();
        const seq = latest;
        markedAt = Date.now();
        rememberSeen(taskId, seq);
        return;
      }
      if (timer !== undefined) return;
      timer = setTimeout(() => { timer = undefined; arm(); }, wait);
    };
    const observe = (id: string, seq: number) => {
      if (stopped || id !== taskId || !(seq > 0)) return;
      latest = Math.max(latest, seq);
      arm();
    };
    const unsubscribe = subscribeWorkActivity(observe);
    const follow = () => {
      if (stopped || hidden() || active || stopStream) return;
      const since = Math.max(0, marked());
      stopStream = streamTaskActivity(taskId, since, (event) => {
        if (event.task_id === taskId && typeof event.seq === "number") observe(taskId, event.seq);
      });
    };
    const onVisibility = () => {
      if (hidden()) { clearTimer(); stopStream?.(); stopStream = undefined; return; }
      follow();
      arm();
    };
    document.addEventListener("visibilitychange", onVisibility);
    follow();
    return () => {
      stopped = true;
      clearTimer();
      unsubscribe();
      stopStream?.();
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [taskId, taskOpen, taskEnded, active, rememberSeen]);

  const projectSubToSave = selection.kind === "project" ? `project/${selection.projectSub}` : "";
  useEffect(() => {
    if (sub === "") return;
    if (selection.kind === "manager") {
      workStorage.setSelection(workManagerSub(selection.managerId, selection.sessionId));
    } else if (selection.kind === "task") {
      workStorage.setSelection(taskId);
    } else if (selection.kind === "project") {
      workStorage.setSelection(projectSubToSave);
    }
  }, [sub, selection.kind, selection.kind === "manager" ? selection.managerId : "", selection.kind === "manager" ? selection.sessionId : "", taskId, projectSubToSave]);

  useEffect(() => {
    if (selection.kind !== "manager") return;
    const ctrl = new AbortController();
    let live = true;
    fetchManagerRoster(ctrl.signal).then((items) => {
      if (live) setManagerRoster(items);
    }).catch(() => {});
    fetchUnifiedManagerSessions(activeManagerId, ctrl.signal).then((rows) => {
      if (live) setActiveSessions(rows);
    }).catch(() => {});
    return () => { live = false; ctrl.abort(); };
  }, [selection.kind, activeManagerId, sessionRefreshToken]);

  useEffect(() => {
    if (!taskId) {
      setTaskAgents([]);
      return;
    }
    const ctrl = new AbortController();
    let live = true;
    fetchChatTargets(ctrl.signal).then((targets) => {
      if (!live || ctrl.signal.aborted) return;
      setTaskAgents(targets.filter((t) => t.task_id === taskId));
    }).catch(() => {
      if (live) setTaskAgents([]);
    });
    return () => { live = false; ctrl.abort(); };
  }, [taskId]);

  const shouldLoadLiveWorkers = Boolean(
    taskId && (selected?.coordinator_mode === "employee" || selectedLiveWorkerId !== null),
  );
  useEffect(() => {
    if (!shouldLoadLiveWorkers || !taskId) return;
    const ctrl = new AbortController();
    let live = true;
    listLiveWorkers(taskId, ctrl.signal).then((res) => {
      if (!live || ctrl.signal.aborted) return;
      setLiveWorkers(res.workers);
      setLiveWorkersConsensus(res.consensus ?? null);
      setLiveWorkersCoordinatorMode(res.coordinator_mode);
      setLiveWorkersReviewEnabled(res.review_enabled === true);
      setLiveWorkersGlobalReviewEnabled(res.global_review_enabled === true);
      setLiveWorkersError(null);
      setSelectedLiveWorkerId((current) =>
        current && !res.workers.some((w) => w.dispatch_id === current)
          ? null
          : current,
      );
    }).catch((err: unknown) => {
      if (!live || ctrl.signal.aborted) return;
      setLiveWorkersError(errorText(err));
    });
    return () => { live = false; ctrl.abort(); };
  }, [taskId, shouldLoadLiveWorkers, liveWorkersRefreshToken]);

  useEffect(() => {
    if (!taskId) return;
    return realtimeHub.subscribe(["live_worker.state", "room.message"], (topic, data) => {
      if (topic === "room.message") {
        if (data.task_id === taskId) {
          setLiveWorkersRefreshToken((n) => n + 1);
        }
        return;
      }
      const ev = data as unknown as LiveWorkerStateEvent;
      if (ev.task_id !== taskId) return;
      if (typeof ev.review_enabled === "boolean") {
        setLiveWorkersReviewEnabled(ev.review_enabled);
      }
      const nextState = typeof ev.worker?.state === "string"
        ? ev.worker.state
        : (typeof ev.state === "string" ? ev.state : "");
      const shouldRefreshConsensus =
        ev.review_verdict !== undefined
        || ev.worker?.review_verdict !== undefined
        || nextState === "idle"
        || nextState === "failed"
        || nextState === "released";
      if (ev.worker && typeof ev.worker === "object") {
        const incoming = ev.worker;
        setLiveWorkers((prev) => {
          const exists = prev.some((w) => w.dispatch_id === incoming.dispatch_id);
          return exists
            ? prev.map((w) => (w.dispatch_id === incoming.dispatch_id ? { ...w, ...incoming } : w))
            : [...prev, incoming];
        });
        if (shouldRefreshConsensus) {
          setLiveWorkersRefreshToken((n) => n + 1);
        }
        return;
      }
      if (typeof ev.dispatch_id === "string" && ev.dispatch_id) {
        let matched = false;
        setLiveWorkers((prev) => prev.map((w) => {
          if (w.dispatch_id !== ev.dispatch_id) return w;
          matched = true;
          return {
            ...w,
            ...(typeof ev.state === "string" && ev.state ? { state: ev.state as LiveWorkerSummary["state"] } : {}),
            ...(ev.review_verdict !== undefined ? { review_verdict: ev.review_verdict as LiveWorkerSummary["review_verdict"] } : {}),
          };
        }));
        if (!matched || shouldRefreshConsensus) setLiveWorkersRefreshToken((n) => n + 1);
      }
    });
  }, [taskId]);

  const openTask = useCallback((id: string) => {
    if (id === taskId) {
      pendingLiveWorkerRef.current = null;
      setSelectedLiveWorkerId(null);
      if (!splitOpen && taskCenterTab !== "conversation") {
        setTaskCenterTab("conversation");
      }
    }
    onNavigate(`task/${encodeURIComponent(id)}`);
  }, [taskId, splitOpen, taskCenterTab, onNavigate]);
  const openProject = useCallback((projectId: string) => {
    if (onOpenProject) {
      onOpenProject(projectId);
    } else {
      onNavigate(workProjectSub(projectId));
    }
  }, [onOpenProject, onNavigate]);
  const handleWorkLinkCapture = useCallback((event: ReactMouseEvent<HTMLDivElement>) => {
    if (event.defaultPrevented || !isPlainClick(event)) return;
    const target = event.target;
    if (!(target instanceof Element)) return;
    const anchor = target.closest<HTMLAnchorElement>("a[href]");
    if (!anchor) return;
    if (anchor.closest("[data-work-list-pane]") || anchor.hasAttribute("data-work-nav-self")) return;
    const href = anchor.getAttribute("href");
    if (!href) return;
    const mapped = workSubFromHash(href);
    if (mapped === null) return;
    event.preventDefault();
    onNavigate(mapped);
  }, [onNavigate]);
  const openTaskAgent = useCallback((id: string, agentId?: string) => {
    onNavigate(workTaskSub(id, agentId));
  }, [onNavigate]);
  const openManager = useCallback((managerId?: string) => {
    onNavigate(workManagerSub(managerId));
  }, [onNavigate]);
  const openManagerSession = useCallback((managerId: string, sessionId: string) => {
    workStorage.setManagerSession(managerId, sessionId);
    onNavigate(workManagerSub(managerId, sessionId));
  }, [onNavigate]);
  const bumpSessions = useCallback(() => {
    setSessionRefreshToken((n) => n + 1);
  }, []);
  const bumpTasks = useCallback(() => {
    setTaskRefreshToken((n) => n + 1);
  }, []);
  const openGatesInWork = useCallback(() => {
    onNavigate(workViewSub("gates"));
  }, [onNavigate]);
  const handleArchiveSelectedDraft = useCallback(async () => {
    if (!taskId || draftActionBusy) return;
    setDraftActionBusy("archive");
    setDraftActionError(null);
    try {
      await archiveTask(taskId);
      bumpTasks();
      openManager("manager");
    } catch (err) {
      setDraftActionError(errorText(err));
    } finally {
      setDraftActionBusy(null);
    }
  }, [taskId, draftActionBusy, bumpTasks, openManager]);
  const handleDeleteSelectedDraft = useCallback(async () => {
    if (!taskId || draftActionBusy) return;
    setDraftActionBusy("delete");
    setDraftActionError(null);
    try {
      await deleteTask(taskId);
      bumpTasks();
      openManager("manager");
    } catch (err) {
      setDraftActionError(errorText(err));
    } finally {
      setDraftActionBusy(null);
    }
  }, [taskId, draftActionBusy, bumpTasks, openManager]);
  const handleCreateHeaderSession = useCallback(async () => {
    if (creatingSession) return;
    setCreatingSession(true);
    try {
      const sid = await createNewAgentSession(activeManagerId);
      openManagerSession(activeManagerId, sid);
      bumpSessions();
    } finally {
      setCreatingSession(false);
    }
  }, [activeManagerId, creatingSession, openManagerSession, bumpSessions]);
  const handleRestoreHeaderSession = useCallback(async (sid: string) => {
    if (restoringSession) return;
    setRestoringSession(true);
    setSessionActionError(null);
    try {
      const ok = await restoreOperatorSession(sid, activeManagerId);
      if (ok) bumpSessions();
    } finally {
      setRestoringSession(false);
    }
  }, [restoringSession, activeManagerId, bumpSessions]);
  const handleArchiveHeaderSession = useCallback(async (sid: string) => {
    if (archivingSession || !sid) return;
    setArchivingSession(true);
    setSessionActionError(null);
    try {
      await archiveManagerSession(sid, activeManagerId);
      bumpSessions();
      const nextActive = activeSessions.find((s) => s.sessionId !== sid && s.state !== "archived");
      if (nextActive) {
        openManagerSession(activeManagerId, nextActive.sessionId);
      } else {
        workStorage.clearManagerSession(activeManagerId);
        openManager("manager");
      }
    } catch (err) {
      setSessionActionError(errorText(err));
    } finally {
      setArchivingSession(false);
    }
  }, [archivingSession, activeManagerId, activeSessions, bumpSessions, openManagerSession, openManager]);
  const handleForkManagerMessage = useCallback(async (message: WorkPaneMessage, sessionId: string) => {
    if (forkingSession || !sessionId) return;
    setForkingSession(true);
    try {
      const result = await forkOperatorSession({
        session_id: sessionId,
        manager: activeManagerId,
        up_to_message_id: message.id,
      });
      openManagerSession(result.manager || activeManagerId, result.session_id);
      bumpSessions();
    } finally {
      setForkingSession(false);
    }
  }, [activeManagerId, forkingSession, openManagerSession, bumpSessions]);

  const openSwitcher = useCallback(() => {
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setSwitcher(true);
  }, []);
  const closeSwitcher = useCallback(() => setSwitcher(false), []);
  const restore = useCallback(() => {
    const target = opener.current;
    opener.current = null;
    target?.focus();
  }, []);

  useEffect(() => {
    if (commandPaletteManaged) return;
    const onKey = (event: KeyboardEvent) => {
      if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== "k" || event.repeat) return;
      if (!finder) return;
      event.preventDefault();
      // Native fullscreen shows only the conversation column. The finder is a sibling
      // outside that element, so opening it would leave Ctrl+K with nothing on screen.
      if (full === "api") return;
      if (!switcher) openSwitcher();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [commandPaletteManaged, finder, switcher, openSwitcher, full]);

  useEffect(() => {
    if (full === "api") setSwitcher(false);
  }, [full]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || switcher || !topDrawer) return;
      event.preventDefault();
      pendingRestore.current = topDrawer;
      setDrawers(stack => stack.filter(item => item !== topDrawer));
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [switcher, topDrawer]);

  const showAttention = selection.kind === "manager" && !attentionCollapsed;
  const workspaceTabs = useWorkspaceTabsStore();

  useEffect(() => {
    const onWorkbenchFocusPane = (event: Event) => {
      const detail = (event as CustomEvent<{ pane?: string; layout?: string }>).detail;
      if (detail?.layout === "split-2") {
        setSplitOpen(true);
      } else if (detail?.layout === "grid-4") {
        workspaceTabs.setLayout("grid-4");
      }
      if (detail?.pane === "chat") {
        setTaskCenterTab("conversation");
      } else if (detail?.pane === "diff") {
        setSplitTab("diff");
        setTaskCenterTab("diff");
      } else if (detail?.pane === "terminal") {
        setTerminalOpen(true);
      } else if (detail?.pane === "browser") {
        setSplitOpen(true);
        setSplitTab("browser");
      }
    };
    const onWorkbenchToggleDiff = () => {
      if (splitOpen && splitTab === "diff") {
        setSplitOpen(false);
      } else {
        setSplitOpen(true);
        setSplitTab("diff");
        setTaskCenterTab("diff");
      }
    };
    const onWorkbenchOpenDiffFile = (event: Event) => {
      const detail = (event as CustomEvent<{ filePath?: string }>).detail;
      if (detail?.filePath) {
        setDiffFocusPath(detail.filePath);
      }
      setSplitTab("diff");
      setTaskCenterTab("diff");
    };
    window.addEventListener(WORKBENCH_FOCUS_PANE_EVENT, onWorkbenchFocusPane);
    window.addEventListener(WORKBENCH_TOGGLE_DIFF_EVENT, onWorkbenchToggleDiff);
    window.addEventListener(WORKBENCH_JUMP_DIFF_EVENT, onWorkbenchOpenDiffFile);
    window.addEventListener(WORKBENCH_OPEN_DIFF_FILE_EVENT, onWorkbenchOpenDiffFile);
    return () => {
      window.removeEventListener(WORKBENCH_FOCUS_PANE_EVENT, onWorkbenchFocusPane);
      window.removeEventListener(WORKBENCH_TOGGLE_DIFF_EVENT, onWorkbenchToggleDiff);
      window.removeEventListener(WORKBENCH_JUMP_DIFF_EVENT, onWorkbenchOpenDiffFile);
      window.removeEventListener(WORKBENCH_OPEN_DIFF_FILE_EVENT, onWorkbenchOpenDiffFile);
    };
  }, [splitOpen, splitTab, workspaceTabs.setLayout]);
  const taskTerminalCwd =
    (selected?.task_workspace?.worktree?.state === "active" ? selected.task_workspace.worktree.path : "")
    || selected?.task_workspace?.workspace_dir
    || selected?.work_dir
    || "";
  const activeSelectedLiveWorker = selectedLiveWorkerId
    ? liveWorkers.find((w) => w.dispatch_id === selectedLiveWorkerId) ?? null
    : null;
  const activeWorkspaceTabId = selection.kind === "manager"
    ? workManagerSub(activeManagerId, selection.sessionId)
    : selection.kind === "task"
      ? (activeSelectedLiveWorker
        ? workTaskSub(taskId, `live-${activeSelectedLiveWorker.dispatch_id}`)
        : workTaskSub(taskId, selectedTaskAgentId))
      : selection.kind === "project"
        ? `project/${selection.projectSub}`
        : selection.kind === "specialist"
          ? workSpecialistSub(selection.specialistId, selection.projectId)
          : selection.kind === "view"
            ? workViewSub(selection.page, selection.sub, selection.query)
            : "manager";
  const activeTabItem = workspaceTabs.tabs.find((t) => t.id === activeWorkspaceTabId) ?? null;
  const effectiveTerminalCwd =
    activeSelectedLiveWorker?.work_dir
    || taskTerminalCwd
    || activeTabItem?.workDir
    || (selection.kind === "project"
      ? projects?.find((p) => p.project_id === selection.projectId)?.work_dir ?? ""
      : "")
    || "";
  useEffect(() => {
    if (!hasDesktopTerminal || !taskId || !effectiveTerminalCwd) {
      setTaskResumeCommand(null);
      return;
    }
    let alive = true;
    fetchLlmRecords({
      task_id: taskId,
      ...(selectedTaskAgentId ? { agent_id: selectedTaskAgentId } : {}),
      limit: 10,
    }).then((records) => {
      if (!alive) return;
      let derived: string | null = null;
      for (const rec of records) {
        const meta = (rec.metadata ?? {}) as Record<string, unknown>;
        const profile = (meta.profile ?? meta.agent ?? {}) as Record<string, unknown>;
        const runtime = (profile.runtime ?? {}) as Record<string, unknown>;
        const runtimeType = typeof runtime.type === "string" ? runtime.type : null;
        const candidate = buildCliResumeCommand(runtimeType, rec.session_id);
        if (candidate) {
          derived = candidate;
          break;
        }
      }
      setTaskResumeCommand(derived);
    }).catch(() => {
      if (alive) setTaskResumeCommand(null);
    });
    return () => { alive = false; };
  }, [hasDesktopTerminal, taskId, effectiveTerminalCwd, selectedTaskAgentId, selected?.status]);

  useEffect(() => {
    if (!hasDesktopTerminal || !effectiveTerminalCwd) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.repeat || !(event.metaKey || event.ctrlKey) || event.altKey || event.key.toLowerCase() !== "j") return;
      event.preventDefault();
      setTerminalOpen((prev) => !prev);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [hasDesktopTerminal, effectiveTerminalCwd]);
  const collapseLeft = useCallback((collapsed: boolean) => {
    setLeftCollapsed(collapsed);
    workStorage.setLeftCollapsed(collapsed);
  }, []);
  const toggleLeftPane = useCallback(() => {
    setLeftCollapsed((prev) => {
      const next = !prev;
      workStorage.setLeftCollapsed(next);
      return next;
    });
  }, []);

  useEffect(() => {
    if (isFull) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.repeat || event.defaultPrevented || !(event.metaKey || event.ctrlKey) || event.altKey || event.shiftKey) return;
      if (event.key !== "\\" && event.code !== "Backslash") return;
      event.preventDefault();
      toggleLeftPane();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [isFull, toggleLeftPane]);

  // Track presence (Electron bridge idle/away + browser activity fallback) and flush deferred
  // unread acknowledgments only once the user is visibly present, focused, and active.
  useEffect(() => {
    let alive = true;
    const flushPendingSeen = () => {
      const pending = pendingSeenRef.current;
      if (!pending || pending.id !== selectionRef.current) return;
      if (!canAutoAckNow()) return;
      pendingSeenRef.current = null;
      rememberSeen(pending.id, pending.seq);
    };
    const refreshDesktopPresence = () => {
      const desktop = window.looperDesktop;
      if (!desktop?.getPresence) return;
      void desktop.getPresence().then((snap) => {
        if (!alive || !snap) return;
        desktopAwayRef.current = Boolean(snap.away);
        if (!snap.away) flushPendingSeen();
      }).catch(() => {});
    };
    const onUserInteraction = () => {
      lastActivityAtRef.current = Date.now();
      desktopAwayRef.current = false;
      flushPendingSeen();
    };
    const onFocusOrVisibility = () => {
      if (document.visibilityState === "visible" && (typeof document.hasFocus !== "function" || document.hasFocus())) {
        lastActivityAtRef.current = Date.now();
        refreshDesktopPresence();
        flushPendingSeen();
      }
    };

    refreshDesktopPresence();
    const unsubPresence = window.looperDesktop?.onPresenceChange?.((snap) => {
      if (!alive || !snap) return;
      desktopAwayRef.current = Boolean(snap.away);
      if (!snap.away) flushPendingSeen();
    });

    window.addEventListener("pointerdown", onUserInteraction, true);
    window.addEventListener("keydown", onUserInteraction, true);
    window.addEventListener("wheel", onUserInteraction, { passive: true, capture: true });
    window.addEventListener("touchstart", onUserInteraction, { passive: true, capture: true });
    window.addEventListener("focus", onFocusOrVisibility);
    document.addEventListener("visibilitychange", onFocusOrVisibility);

    return () => {
      alive = false;
      unsubPresence?.();
      window.removeEventListener("pointerdown", onUserInteraction, true);
      window.removeEventListener("keydown", onUserInteraction, true);
      window.removeEventListener("wheel", onUserInteraction, true);
      window.removeEventListener("touchstart", onUserInteraction, true);
      window.removeEventListener("focus", onFocusOrVisibility);
      document.removeEventListener("visibilitychange", onFocusOrVisibility);
    };
  }, [canAutoAckNow, rememberSeen]);

  // Record visited tasks/sessions in bounded back/forward navigation history.
  const currentNavSub = selection.kind === "manager"
    ? workManagerSub(selection.managerId, selection.sessionId)
    : selection.kind === "task"
      ? workTaskSub(taskId, selectedTaskAgentId)
      : selection.kind === "project"
        ? `project/${selection.projectSub}`
        : sub;

  useEffect(() => {
    if (!currentNavSub) return;
    if (navigatingFromHistoryRef.current) {
      navigatingFromHistoryRef.current = false;
      return;
    }
    navHistoryRef.current.push(currentNavSub);
  }, [currentNavSub]);

  const inConversationView = selection.kind === "manager"
    || (selection.kind === "task" && Boolean(selected) && (splitOpen || taskCenterTab === "conversation"));

  useEffect(() => {
    if (!inConversationView) setChatFindOpen(false);
  }, [inConversationView]);

  const [shortcutBindings, setShortcutBindings] = useState(() => getEffectiveBindings());
  useEffect(() => {
    const sync = () => setShortcutBindings(getEffectiveBindings());
    window.addEventListener(SHORTCUTS_CHANGED_EVENT, sync);
    return () => window.removeEventListener(SHORTCUTS_CHANGED_EVENT, sync);
  }, []);

  const navigateFromHistory = useCallback((direction: "back" | "forward") => {
    const target = direction === "back" ? navHistoryRef.current.back() : navHistoryRef.current.forward();
    if (!target) return;
    navigatingFromHistoryRef.current = true;
    onNavigate(target);
  }, [onNavigate]);

  // Full keyboard navigation flow: prev/next task/session, history back/forward,
  // Mod+1..9 quick jump (Desktop only), Mod+F in-conversation find, Mod+/ shortcuts help.
  useEffect(() => {
    const isMac = detectMacPlatform();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.repeat || event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
      if (switcher || quickSquadOpen || brainstormOpen) return;

      if (matchesShortcutEvent(event, shortcutBindings.shortcuts_help, isMac)) {
        if (isTerminalElement(event.target) || isTerminalElement(document.activeElement)) return;
        event.preventDefault();
        setShortcutsHelpOpen((prev) => !prev);
        return;
      }

      if (shortcutsHelpOpen) return;

      if (matchesShortcutEvent(event, shortcutBindings.find_in_chat, isMac)) {
        // Never hijack native browser/editor/terminal find outside active conversation focus.
        if (!inConversationView) return;
        if (isNonConversationFocused(event.target) || isNonConversationFocused(document.activeElement)) return;
        event.preventDefault();
        setChatFindOpen(true);
        setChatFindFocusNonce((n) => n + 1);
        return;
      }

      // Guard list & history navigation chords from hijacking editable inputs or xterm terminals.
      if (isEditableOrTerminal(event.target) || isEditableOrTerminal(document.activeElement)) {
        return;
      }

      if (matchesShortcutEvent(event, shortcutBindings.prev_work_item, isMac)) {
        const items = collectVisibleWorkNavSubs(listRef.current);
        if (items.length === 0) return;
        event.preventDefault();
        const idx = items.indexOf(currentNavSub);
        const nextIdx = idx === -1 ? items.length - 1 : Math.max(0, idx - 1);
        const target = items[nextIdx];
        if (target && target !== currentNavSub) onNavigate(target);
        return;
      }

      if (matchesShortcutEvent(event, shortcutBindings.next_work_item, isMac)) {
        const items = collectVisibleWorkNavSubs(listRef.current);
        if (items.length === 0) return;
        event.preventDefault();
        const idx = items.indexOf(currentNavSub);
        const nextIdx = idx === -1 ? 0 : Math.min(items.length - 1, idx + 1);
        const target = items[nextIdx];
        if (target && target !== currentNavSub) onNavigate(target);
        return;
      }

      if (matchesShortcutEvent(event, shortcutBindings.history_back, isMac)) {
        if (!navHistoryRef.current.canBack()) return;
        event.preventDefault();
        navigateFromHistory("back");
        return;
      }

      if (matchesShortcutEvent(event, shortcutBindings.history_forward, isMac)) {
        if (!navHistoryRef.current.canForward()) return;
        event.preventDefault();
        navigateFromHistory("forward");
        return;
      }

      // Mod+1..9 direct jump to top 9 visible items — restricted to Looper Desktop (Electron)
      // so regular web browsers keep their native tab-switching shortcuts untouched.
      const modOnly = isMac ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey;
      if (window.looperDesktop && modOnly && !event.altKey && !event.shiftKey && /^[1-9]$/.test(event.key)) {
        const items = collectVisibleWorkNavSubs(listRef.current);
        const target = items[Number(event.key) - 1];
        if (target) {
          event.preventDefault();
          if (target !== currentNavSub) onNavigate(target);
        }
      }
    };

    const onMouseUp = (event: MouseEvent) => {
      if (event.button !== 3 && event.button !== 4) return;
      if (switcher || quickSquadOpen || brainstormOpen || shortcutsHelpOpen) return;
      if (isEditableOrTerminal(event.target) || isEditableOrTerminal(document.activeElement)) return;
      if (event.button === 3 && navHistoryRef.current.canBack()) {
        event.preventDefault();
        navigateFromHistory("back");
      } else if (event.button === 4 && navHistoryRef.current.canForward()) {
        event.preventDefault();
        navigateFromHistory("forward");
      }
    };

    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("mouseup", onMouseUp);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("mouseup", onMouseUp);
    };
  }, [
    switcher,
    quickSquadOpen,
    brainstormOpen,
    shortcutsHelpOpen,
    shortcutBindings,
    inConversationView,
    currentNavSub,
    onNavigate,
    navigateFromHistory,
  ]);

  const toggleAttention = () => {
    setAttentionCollapsed((prev) => {
      const next = !prev;
      workStorage.setAttentionCollapsed(next);
      return next;
    });
  };
  const activeManagerInfo = managerRoster.find((m) => m.id === activeManagerId);
  const activeManagerLabel = formatEmployeeDisplayName(
    { id: activeManagerId, name: activeManagerInfo?.name ?? "" },
    locale,
  );
  const enabledRoster = managerRoster.filter((m) => m.enabled);
  const currentSessionMeta = activeSessions.find((s) => s.sessionId === activeManagerSessionId);
  const currentManagerSessionId = activeManagerSessionId || currentSessionMeta?.sessionId || "";
  const bumpLiveWorkers = useCallback(() => {
    setLiveWorkersRefreshToken((n) => n + 1);
  }, []);
  const handleSelectTaskCoordinator = useCallback((targetTaskId: string) => {
    closeDrawer("list");
    pendingLiveWorkerRef.current = null;
    if (targetTaskId === taskId) {
      setSelectedLiveWorkerId(null);
      if (!splitOpen && taskCenterTab !== "conversation") {
        setTaskCenterTab("conversation");
      }
      if (selectedTaskAgentId) {
        openTaskAgent(targetTaskId);
      }
      return;
    }
    openTask(targetTaskId);
  }, [closeDrawer, taskId, splitOpen, taskCenterTab, selectedTaskAgentId, openTaskAgent, openTask]);

  const handleSelectStepAgent = useCallback((targetTaskId: string, agentId: string) => {
    closeDrawer("list");
    pendingLiveWorkerRef.current = null;
    setSelectedLiveWorkerId(null);
    if (!splitOpen && taskCenterTab !== "conversation") {
      setTaskCenterTab("conversation");
    }
    openTaskAgent(targetTaskId, agentId);
  }, [closeDrawer, splitOpen, taskCenterTab, openTaskAgent]);

  const handleSelectLiveWorker = useCallback((targetTaskId: string, worker: LiveWorkerSummary) => {
    closeDrawer("list");
    if (targetTaskId === taskId) {
      setSelectedLiveWorkerId(worker.dispatch_id);
      setLiveWorkers((prev) =>
        prev.some((w) => w.dispatch_id === worker.dispatch_id) ? prev : [...prev, worker],
      );
      if (!splitOpen && taskCenterTab !== "conversation") {
        setTaskCenterTab("conversation");
      }
      if (selectedTaskAgentId) {
        openTaskAgent(targetTaskId);
      }
      return;
    }
    pendingLiveWorkerRef.current = { taskId: targetTaskId, worker };
    openTask(targetTaskId);
  }, [closeDrawer, taskId, splitOpen, taskCenterTab, selectedTaskAgentId, openTaskAgent, openTask]);
  const handleReviewChanged = useCallback((res: SetLiveWorkerReviewResponse) => {
    setLiveWorkersReviewEnabled(res.review_enabled);
    setLiveWorkersGlobalReviewEnabled(res.global_review_enabled);
    setLiveWorkersRefreshToken((n) => n + 1);
  }, []);
  const handleReleaseIdleWorkers = useCallback(async () => {
    if (!taskId || releasingIdleWorkers) return;
    const idleWorkers = liveWorkers.filter((w) => w.state === "idle");
    if (idleWorkers.length === 0) return;
    setReleasingIdleWorkers(true);
    setLiveWorkersError(null);
    setLiveWorkersNotice(null);
    try {
      const results = await Promise.allSettled(
        idleWorkers.map((w) =>
          stopLiveWorker({ task_id: taskId, dispatch_id: w.dispatch_id, action: "release" }),
        ),
      );
      const releasedCount = results.filter((r) => r.status === "fulfilled").length;
      const failedCount = results.length - releasedCount;
      if (releasedCount > 0) {
        setLiveWorkersNotice(
          tx(
            `已释放 ${releasedCount} 个空闲席位。`,
            `Released ${releasedCount} idle worker${releasedCount === 1 ? "" : "s"}.`,
          ),
        );
      }
      if (failedCount > 0) {
        setLiveWorkersError(
          tx(
            `有 ${failedCount} 个席位释放失败，请重试。`,
            `Failed to release ${failedCount} worker${failedCount === 1 ? "" : "s"}.`,
          ),
        );
      }
      setLiveWorkersRefreshToken((n) => n + 1);
    } finally {
      setReleasingIdleWorkers(false);
    }
  }, [taskId, releasingIdleWorkers, liveWorkers, tx]);

  const canArchiveCurrentSession = Boolean(
    activeManagerId === "manager" && currentManagerSessionId && currentSessionMeta?.state !== "archived",
  );
  const isEmployeeMode = selected?.coordinator_mode === "employee" || liveWorkersCoordinatorMode === "employee";
  const hasHistoricalSteps = (selected?.steps?.length ?? 0) > 0;
  const stepAgents = filterLegacyStepAgents(taskAgents, isEmployeeMode, hasHistoricalSteps);
  const plannerAgent = taskAgents.find((t) => t.kind === "planner");
  const selectedStepAgent = selectedTaskAgentId ? stepAgents.find((t) => t.id === selectedTaskAgentId) : undefined;
  const selectedLiveWorker = selectedLiveWorkerId
    ? liveWorkers.find((w) => w.dispatch_id === selectedLiveWorkerId) ?? null
    : null;
  const taskManagerId = selected?.manager_id || liveWorkers[0]?.manager_id || "manager";
  const taskCoordinatorLabel = formatEmployeeDisplayName(
    {
      id: taskManagerId,
      name: selected?.manager_name?.trim() || managerRoster.find((m) => m.id === taskManagerId)?.name || "",
    },
    locale,
  );
  const idleLiveWorkerCount = liveWorkers.filter((w) => w.state === "idle").length;

  // Redirect #work/task/<id>/agent/live-<dispatch_id> deep links into the interactive LiveWorkerPanel.
  useEffect(() => {
    if (
      !taskId
      || !selectedTaskAgentId
      || !selectedTaskAgentId.startsWith("live-")
      || selectedTaskAgentId.length <= "live-".length
    ) {
      return;
    }
    const dispatchId = selectedTaskAgentId.slice("live-".length);
    setSelectedLiveWorkerId(dispatchId);
    if (!splitOpen && taskCenterTab !== "conversation") {
      setTaskCenterTab("conversation");
    }
    openTaskAgent(taskId);
  }, [taskId, selectedTaskAgentId, splitOpen, taskCenterTab, openTaskAgent]);

  const activeTaskAgentsSnapshot: ActiveTaskAgentsSnapshot | null = selected
    ? {
      taskId,
      projectId: selected.project_id ?? null,
      status: selected.status,
      isEmployeeMode,
      coordinatorLabel: isEmployeeMode ? taskCoordinatorLabel : tx("规划者", "Planner"),
      liveWorkers: liveWorkers.filter((w) => w.task_id === taskId),
      stepAgents,
    }
    : null;
  const rootPx = rootRem();
  // The attention column sits beside the manager conversation from the `xl` breakpoint (80rem) up.
  const attentionBeside = showAttention && viewportPx >= 80 * rootPx - 0.5;
  const reservedPx = attentionBeside ? 20 * rootPx : 0;
  const leftInFlowOpen = listInFlow && !leftCollapsed;
  const rightOpen = threeColumns && Boolean(selected) && !rightCollapsed;
  const fitted = fitWorkColumns({
    viewportPx, rootPx, leftRem: leftPref, rightRem: rightPref, leftOpen: leftInFlowOpen, rightOpen, reservedPx,
  });
  const leftMax = workColumnDragMax({
    side: "left", viewportPx, rootPx, otherRem: rightOpen ? fitted.rightRem : 0, leftOpen: true, rightOpen, reservedPx,
  });
  const rightMax = workColumnDragMax({
    side: "right", viewportPx, rootPx, otherRem: leftInFlowOpen ? fitted.leftRem : 0, leftOpen: leftInFlowOpen, rightOpen: true, reservedPx: 0,
  });
  const remember = (next: number) => Math.round(next * 10) / 10;
  // A drag that cannot grow past the width already on screen must not replace a wider stored preference.
  const commitColumn = (side: "left" | "right", next: number) => {
    const width = remember(next);
    const shown = side === "left" ? fitted.leftRem : fitted.rightRem;
    const pref = side === "left" ? leftPref : rightPref;
    if (Math.abs(width - shown) < 0.05 && width < pref - 0.05) return;
    if (side === "left") { setLeftPref(width); workStorage.setColLeft(width); }
    else { setRightPref(width); workStorage.setColRight(width); }
  };
  const collapseRight = (collapsed: boolean) => { setRightCollapsed(collapsed); workStorage.setRightCollapsed(collapsed); };
  const drawerZ = (which: Drawer) => {
    const visible = drawers.filter(item => (item === "list" ? listOpen : detailOpen));
    const index = visible.lastIndexOf(which);
    return index === visible.length - 1 ? 50 : 40;
  };
  const heading = selected ? taskTitle(selected.title, selected.created_at, selected.task_id, locale) : "";
  const activeTabTitle = selection.kind === "manager"
    ? (currentSessionMeta?.title || activeManagerLabel)
    : selection.kind === "task"
      ? (selectedLiveWorker
        ? `${heading || taskId} › ${selectedLiveWorker.seat_key}`
        : (heading || taskId))
      : selection.kind === "project"
        ? (projects?.find((p) => p.project_id === selection.projectId)?.name ?? selection.projectId)
        : selection.kind === "specialist"
          ? selection.specialistId
          : selection.kind === "view"
            ? tx(EMBEDDED_VIEW_LABELS[selection.page].zh, EMBEDDED_VIEW_LABELS[selection.page].en)
            : activeManagerLabel;
  const activeTabRuntimeState: WorkspaceTabRuntimeState = selection.kind === "task"
    ? (selected?.gates?.some((g) => g.state === "open" || g.state === "discussing")
      ? "needs_you"
      : (selectedLiveWorker?.state === "working"
        || selectedLiveWorker?.state === "starting"
        || (selected && isActiveTask(selected)))
        ? "working"
        : "idle")
    : "idle";

  const { openTab: openIdeTab, closeTab: closeIdeTab, syncFleet: syncIdeFleet } = workspaceTabs;
  useEffect(() => {
    if (!activeWorkspaceTabId) return;
    openIdeTab(
      {
        id: activeWorkspaceTabId,
        sub: activeWorkspaceTabId,
        title: activeTabTitle,
        botId: selection.kind === "manager" ? activeManagerId : (selected?.manager_id ?? null),
        botName: selection.kind === "manager" ? activeManagerLabel : taskCoordinatorLabel,
        projectId: selection.kind === "project" ? selection.projectId : (selected?.project_id ?? null),
        workDir: effectiveTerminalCwd || null,
        runtimeState: activeTabRuntimeState,
      },
      { focus: true },
    );
  }, [
    openIdeTab,
    activeWorkspaceTabId,
    activeTabTitle,
    selection.kind,
    activeManagerId,
    activeManagerLabel,
    selected?.manager_id,
    selected?.project_id,
    selection.kind === "project" ? selection.projectId : "",
    taskCoordinatorLabel,
    effectiveTerminalCwd,
    activeTabRuntimeState,
  ]);

  const handleSelectIdeTab = useCallback(
    (tab: WorkspaceTabItem, options?: { openInSidePane?: boolean }) => {
      if (options?.openInSidePane) {
        openIdeTab(tab, { openInSidePane: true, focus: false });
        return;
      }
      openIdeTab(tab, { focus: true });
      if (tab.sub !== activeWorkspaceTabId) {
        onNavigate(tab.sub);
      }
    },
    [openIdeTab, activeWorkspaceTabId, onNavigate],
  );

  const handleCloseIdeTab = useCallback(
    (tabId: string) => {
      const remaining = workspaceTabs.tabs.filter((t) => t.id !== tabId);
      closeIdeTab(tabId);
      if (tabId === activeWorkspaceTabId) {
        const nextTab = [...remaining].sort((a, b) => b.lastVisitedAt - a.lastVisitedAt)[0];
        if (nextTab) {
          onNavigate(nextTab.sub);
        } else {
          openManager("manager");
        }
      }
    },
    [workspaceTabs.tabs, closeIdeTab, activeWorkspaceTabId, onNavigate, openManager],
  );

  const handleSelectFleetWorker = useCallback(
    (worker: FleetPulseWorker, options: { openInSidePane: boolean }) => {
      const targetSub = worker.task_id
        ? workTaskSub(worker.task_id, `live-${worker.dispatch_id}`)
        : workManagerSub(worker.manager_id, worker.chat_session_id || undefined);
      const tabPayload = {
        id: targetSub,
        sub: targetSub,
        title: `${worker.bot_name || worker.manager_id} › ${worker.seat_key}`,
        botId: worker.manager_id,
        botName: worker.bot_name || worker.manager_id,
        projectId: worker.project_id ?? null,
        workDir: worker.work_dir || null,
        runtimeState: (worker.state === "working" || worker.state === "starting"
          ? "working"
          : "idle") as WorkspaceTabRuntimeState,
      };
      if (options.openInSidePane) {
        openIdeTab(tabPayload, { openInSidePane: true, focus: false });
        return;
      }
      openIdeTab(tabPayload, { focus: true });
      onNavigate(targetSub);
    },
    [openIdeTab, onNavigate],
  );

  const handleFleetSnapshot = useCallback(
    (snap: FleetPulseResponse) => {
      const runtimeMap = new Map<string, WorkspaceTabRuntimeState>();
      for (const s of snap.active_sessions) {
        if (s.legacy_task_id) {
          runtimeMap.set(workTaskSub(s.legacy_task_id), s.runtime_state);
        }
        if (s.chat_session_id) {
          runtimeMap.set(workManagerSub(s.bot_id, s.chat_session_id), s.runtime_state);
        }
      }
      for (const w of snap.active_workers) {
        const state: WorkspaceTabRuntimeState =
          w.state === "working" || w.state === "starting" ? "working" : "idle";
        if (w.task_id) {
          runtimeMap.set(workTaskSub(w.task_id, `live-${w.dispatch_id}`), state);
        }
      }
      syncIdeFleet(runtimeMap);
    },
    [syncIdeFleet],
  );

  const isDesktopMainWindow =
    typeof window !== "undefined"
    && Boolean(window.looperDesktop)
    && !window.location.hash.includes("popout=1")
    && window.opener == null;

  const secondaryIdePanes =
    !isFull && viewportPx >= 1024 && workspaceTabs.layout !== "single"
      ? workspaceTabs.visibleTabs
          .filter((t) => t.id !== activeWorkspaceTabId)
          .slice(0, Math.max(0, visiblePaneCapacity(workspaceTabs.layout) - 1))
      : [];

  useEffect(() => {
    if (isFull) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.repeat || event.defaultPrevented || event.isComposing || event.keyCode === 229 || isEditableOrTerminal(event.target)) return;
      if (
        event.altKey
        && !event.metaKey
        && !event.ctrlKey
        && !event.shiftKey
        && (event.code === "KeyT" || event.key.toLowerCase() === "t")
      ) {
        event.preventDefault();
        void handleCreateHeaderSession();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [isFull, handleCreateHeaderSession]);
  const listButton = !isFull ? (
    !listInFlow ? (
      <button
        ref={listOpener}
        type="button"
        aria-haspopup="dialog"
        aria-expanded={listOpen}
        aria-label={tx("打开任务列表", "Open task list")}
        title={tx("任务列表", "Task list")}
        onClick={() => openDrawer("list")}
        className={ICON_BTN}
      >
        <PanelLeftOpen className="h-4 w-4" aria-hidden="true" />
      </button>
    ) : leftCollapsed ? (
      <button
        type="button"
        onClick={() => collapseLeft(false)}
        aria-label={tx("展开左栏", "Expand left pane")}
        title={tx("展开左栏 (⌘\\)", "Expand left pane (⌘\\)")}
        aria-pressed={false}
        className={ICON_BTN}
      >
        <PanelLeftOpen className="h-4 w-4" aria-hidden="true" />
      </button>
    ) : null
  ) : null;

  const [profileState, setProfileState] = useState<{ taskId: string; snapshot: TaskManagerSnapshot } | null>(null);
  const loadTaskProfile = Boolean(taskId && selected && !isUnstartedTask(selected.status) && globalMode === "task");
  useEffect(() => {
    if (!loadTaskProfile) return;
    const ctrl = new AbortController();
    let alive = true;
    getTaskManagerProfile(taskId, ctrl.signal).then((view) => {
      if (!alive || ctrl.signal.aborted) return;
      setProfileState(view ? { taskId, snapshot: profileSnapshotFrom(view) } : null);
    }).catch(() => {
      if (!alive || ctrl.signal.aborted) return;
      setProfileState((current) => current?.taskId === taskId ? null : current);
    });
    return () => { alive = false; ctrl.abort(); };
  }, [taskId, loadTaskProfile]);
  const profileSnapshot = loadTaskProfile && profileState?.taskId === taskId ? profileState.snapshot : null;
  const rereadTaskProfile = useCallback(async () => {
    const view = await getTaskManagerProfile(taskId);
    if (!view) throw new Error(tx("Bot 模型读取失败", "Failed to load execution model"));
    const next = profileSnapshotFrom(view);
    if (pageLive.current && selectionRef.current === taskId) {
      setProfileState({ taskId, snapshot: next });
    }
    return next;
  }, [taskId, tx]);

  const appendToTaskComposer = useCallback((snippet: string) => {
    if (!taskId || !snippet.trim()) return;
    const identity = (isEmployeeMode || globalMode === "task")
      ? ({ kind: "task", taskId } as const)
      : ({ kind: "planner", taskId } as const);
    const key = workConversationKey(identity);
    const existing = conversations.read(key).draft;
    const separator = existing.trim() ? (snippet.includes("\n") ? "\n\n" : " ") : "";
    conversations.patch(key, { draft: `${existing.trimEnd()}${separator}${snippet}` });
    if (!splitOpen && taskCenterTab !== "conversation") {
      setTaskCenterTab("conversation");
    }
    window.setTimeout(() => {
      conversation.current
        ?.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息"], textarea[aria-label="Message"]')
        ?.focus();
    }, 0);
  }, [taskId, isEmployeeMode, globalMode, conversations, splitOpen, taskCenterTab]);

  const appendToManagerComposer = useCallback((snippet: string) => {
    if (!snippet.trim()) return;
    const key = workConversationKey({
      kind: "manager",
      managerId: activeManagerId,
      sessionId: currentManagerSessionId || activeManagerSessionId || workStorage.managerSession(activeManagerId) || "",
    });
    const existing = conversations.read(key).draft;
    const separator = existing.trim() ? (snippet.includes("\n") ? "\n\n" : " ") : "";
    conversations.patch(key, { draft: `${existing.trimEnd()}${separator}${snippet}` });
    window.setTimeout(() => {
      conversationColumn.current
        ?.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息"], textarea[aria-label="Message"]')
        ?.focus();
    }, 0);
  }, [activeManagerId, activeManagerSessionId, currentManagerSessionId, conversations]);

  const handleTaskArtifactsChange = useCallback((collection: { groups: ArtifactGroup[] }) => {
    setTaskArtifacts(collection.groups);
  }, []);

  const handleManagerArtifactsChange = useCallback((collection: { groups: ArtifactGroup[] }) => {
    setManagerArtifacts(collection.groups);
  }, []);

  const handleOpenTaskArtifact = useCallback((artifact: MarkdownArtifactRef) => {
    setFocusedTaskArtifact({ id: artifact.id, version: artifact.version });
    setSplitOpen(true);
    setSplitTab("artifacts");
    setTaskCenterTab("conversation");
    if (taskId) writeWorkSplitState(taskId, { open: true, tab: "artifacts" });
  }, [taskId]);

  const handleOpenManagerArtifact = useCallback((artifact: MarkdownArtifactRef) => {
    setFocusedManagerArtifact({ id: artifact.id, version: artifact.version });
    setManagerArtifactsOpen(true);
  }, []);

  const toggleSplitMode = useCallback(() => {
    setSplitOpen((prev) => {
      if (!prev) {
        let nextTab = splitTab;
        if (taskCenterTab === "trace" || taskCenterTab === "diff" || taskCenterTab === "files" || taskCenterTab === "artifacts" || taskCenterTab === "preview" || taskCenterTab === "git_pr" || taskCenterTab === "room") {
          nextTab = taskCenterTab;
          setSplitTab(nextTab);
        }
        setTaskCenterTab("conversation");
        if (taskId) writeWorkSplitState(taskId, { open: true, tab: nextTab });
        return true;
      }
      if (taskId) writeWorkSplitState(taskId, { open: false });
      return false;
    });
  }, [taskCenterTab, splitTab, taskId]);

  const selectCenterView = useCallback((next: "conversation" | WorkSplitInspectorTab) => {
    if (next === "conversation") {
      setSplitOpen(false);
      setTaskCenterTab("conversation");
      if (taskId) writeWorkSplitState(taskId, { open: false });
      return;
    }
    if (splitOpen) {
      setSplitTab(next);
      if (taskId) writeWorkSplitState(taskId, { tab: next });
    } else {
      setTaskCenterTab(next);
    }
  }, [splitOpen, taskId]);

  const detailBody = selected ? (() => {
    const steps = selected.steps ?? [];
    const verifiedSteps = steps.filter((s) => s.status === "verified").length;
    const stepsSummary = steps.length > 0 ? `${verifiedSteps}/${steps.length}` : tx("0 步", "0 steps");
    const gates = selected.gates ?? [];
    const openGatesCount = gates.filter((g) => g.state === "open" || g.state === "discussing").length;
    const gatesSummary = openGatesCount > 0 ? tx(`${openGatesCount} 待处理`, `${openGatesCount} open`) : tx(`${gates.length} 个`, `${gates.length}`);
    const reqVersions = selected.requirement_versions ?? [];
    const reqVersion = reqVersions.length > 0 ? Math.max(...reqVersions.map((v) => v.version)) : (selected.requirement ? 1 : null);
    const reqSummary = reqVersion !== null ? `v${reqVersion}` : tx("未填写", "Empty");
    const modelSummary = profileSnapshot?.effective?.model || profileSnapshot?.effective?.name || null;
    const costSummary = selected.cost && selected.cost.runs > 0 && Number.isFinite(selected.cost.cost_usd)
      ? formatUsd(selected.cost.cost_usd)
      : null;

    const hideEmptyLegacySteps = isEmployeeMode && steps.length === 0;

    return (
      <div className="divide-y divide-border/60">
        {!hideEmptyLegacySteps && (
          <WorkCollapsibleSection
            id="detail-steps"
            title={tx("执行步骤", "Steps")}
            summary={stepsSummary}
            defaultOpen={isActiveTask(selected) || steps.length > 0}
            className="border-b-0"
          >
            <WorkSteps task={selected} onOpenGate={step => openGate(step.step_key)} />
          </WorkCollapsibleSection>
        )}

        <WorkCollapsibleSection
          id="detail-gates"
          title={tx("审批关卡", "User Gates")}
          summary={gatesSummary}
          defaultOpen={openGatesCount > 0}
          className="border-b-0"
        >
          <WorkGates task={selected} onOpenGate={openGate} />
        </WorkCollapsibleSection>

        {!draftControls && (
          <WorkCollapsibleSection
            id="detail-controls"
            title={tx("控制操作", "Controls")}
            summary={workStatusLabel(selected.status, locale)}
            defaultOpen={false}
            className="border-b-0"
          >
            <WorkControls
              task={selected}
              onRefresh={refreshDetail}
              onDeleted={() => { bumpTasks(); openManager("manager"); }}
            />
          </WorkCollapsibleSection>
        )}

        <WorkCollapsibleSection
          id="detail-requirement"
          title={tx("需求说明", "Requirement")}
          summary={reqSummary}
          defaultOpen={false}
          className="border-b-0"
        >
          <WorkRequirement task={selected} onRefresh={async () => { await refreshDetail(); }} />
        </WorkCollapsibleSection>

        {profileSnapshot && (
          <WorkCollapsibleSection
            id="detail-model"
            title={tx("执行模型", "Execution model")}
            summary={modelSummary}
            defaultOpen={false}
            className="border-b-0"
          >
            <WorkTaskManagerModel
              mode="task"
              taskId={taskId}
              snapshot={profileSnapshot}
              onReread={rereadTaskProfile}
            />
          </WorkCollapsibleSection>
        )}

        {selected.project_id && (
          <WorkCollapsibleSection
            id="detail-sandbox"
            title={tx("沙盒环境", "Sandbox")}
            summary={tx("网络白名单", "Network allowlist")}
            defaultOpen={false}
            className="border-b-0"
          >
            <WorkTaskSandbox projectId={selected.project_id ?? null} />
          </WorkCollapsibleSection>
        )}

        <WorkCollapsibleSection
          id="detail-changes"
          title={tx("文件改动", "Changed files")}
          summary={isUnstartedTask(selected.status) ? tx("未开始", "Not started") : undefined}
          defaultOpen={false}
          className="border-b-0"
        >
          <div className="p-4">
            <WorkChanges
              taskId={taskId}
              visible
              pendingWorkspace={isUnstartedTask(selected.status)}
              awaitingWorkspace={awaitingTaskWorkspace(selected.status)}
              onSelectFile={(path) => {
                setDiffFocusPath(path);
                if (splitOpen) {
                  setSplitTab("diff");
                  if (taskId) writeWorkSplitState(taskId, { tab: "diff" });
                } else {
                  setTaskCenterTab("diff");
                }
              }}
            />
          </div>
        </WorkCollapsibleSection>

        <WorkCollapsibleSection
          id="detail-cost"
          title={tx("花费统计", "Cost")}
          summary={costSummary}
          defaultOpen={false}
          className="border-b-0"
        >
          <WorkCost task={selected} />
        </WorkCollapsibleSection>
      </div>
    );
  })() : null;

  const hideListAside = isFull || (listInFlow ? leftCollapsed : !listOpen);
  const preferredProjectId = selection.kind === "project" ? selection.projectId : (selected?.project_id ?? null);

  return (
    <div onClickCapture={handleWorkLinkCapture} className="flex h-full min-h-0 w-full min-w-0 overflow-x-hidden">
      <aside
        ref={listRef}
        data-work-list-pane=""
        aria-label={tx("任务列表", "Task list")}
        inert={hideListAside || (listInFlow && detailOpen) ? true : undefined}
        hidden={hideListAside ? true : undefined}
        role={listOpen && !isFull ? "dialog" : undefined}
        aria-modal={listOpen && !isFull ? true : undefined}
        onKeyDown={event => { if (listOpen && !isFull && topDrawer === "list") trapTab(event, listRef.current); }}
        className={hideListAside
          ? "hidden"
          : listInFlow
            ? "flex h-full min-h-0 shrink-0 flex-col border-r border-border/70"
            : "fixed inset-y-0 left-0 flex min-h-0 w-[min(20rem,calc(100vw-3rem))] flex-col overflow-y-auto border-r border-border bg-background"}
        style={listInFlow && !leftCollapsed
          ? { width: threeColumns ? `${fitted.leftRem}rem` : "20rem" }
          : !listInFlow
            ? { zIndex: drawerZ("list") }
            : undefined}
      >
        {listOpen && !isFull && <div className="shrink-0 border-b border-border p-3"><Button type="button" variant="outline" onClick={() => closeDrawer("list")}>{tx("关闭", "Close")}</Button></div>}
        <div className="min-h-0 flex-1">
        <WorkList
          selection={selection}
          activeManagerSessionId={activeManagerSessionId}
          sessionRefreshToken={sessionRefreshToken}
          taskRefreshToken={taskRefreshToken}
          preferredProjectId={preferredProjectId}
          selectedLiveWorkerDispatchId={selectedLiveWorkerId}
          selectedTaskAgentId={selectedTaskAgentId}
          selectedTaskManagerId={selected?.manager_id ?? liveWorkers[0]?.manager_id ?? null}
          activeTaskAgentsSnapshot={activeTaskAgentsSnapshot}
          onOpenTask={openTask}
          onOpenManager={openManager}
          onSelectSession={openManagerSession}
          onSelectCoordinator={handleSelectTaskCoordinator}
          onSelectLiveWorker={handleSelectLiveWorker}
          onSelectStepAgent={handleSelectStepAgent}
          onOpenSpecialist={(spec) => {
            closeDrawer("list");
            onNavigate(workSpecialistSub(spec.id, spec.project_id ?? undefined));
          }}
          onCreateProjectSession={async (projectId) => {
            try {
              const created = await createBotSession({
                bot_id: activeManagerId || "manager",
                project_id: projectId,
              });
              closeDrawer("list");
              bumpSessions();
              openManagerSession(created.session.bot_id, created.session.chat_session_id);
            } catch (err) {
              setSessionActionError(errorText(err));
            }
          }}
          onOpenProject={openProject}
          onOpenGates={openGatesInWork}
          onCollapseLeft={listInFlow ? () => collapseLeft(true) : undefined}
          onFinder={onFinder}
          onFind={openSwitcher}
        />
        </div>
      </aside>
      {threeColumns && !isFull && !leftCollapsed && <ColumnHandle label={tx("调整左栏宽度", "Resize left pane")} edge="left" value={fitted.leftRem} min={Math.min(WORK_LEFT_COLUMN.min, leftMax)} max={leftMax} onChange={next => commitColumn("left", next)} />}
      <div inert={!isFull && topDrawer ? true : undefined} className="flex h-full min-h-0 min-w-0 flex-1 flex-col xl:flex-row">
        <div
          ref={conversationColumn}
          data-work-fullscreen={isFull ? full : undefined}
          className={full === "overlay"
            ? "fixed inset-0 z-50 flex h-dvh min-h-0 w-screen flex-col bg-background"
            : full === "api"
              ? "flex h-full min-h-0 w-full flex-1 flex-col bg-background"
              : "flex h-full min-h-0 min-w-0 flex-1 flex-col"}
        >
          <DesktopApprovalBanner />
          {!isFull && workspaceTabs.tabs.length > 0 && (
            <WorkIdeTabBar
              tabs={workspaceTabs.tabs}
              activeTabId={activeWorkspaceTabId}
              visiblePaneIds={workspaceTabs.paneIds}
              layout={workspaceTabs.layout}
              activeWorkDir={effectiveTerminalCwd || null}
              creatingTab={creatingSession}
              onSelectTab={handleSelectIdeTab}
              onCloseTab={handleCloseIdeTab}
              onNewTab={() => void handleCreateHeaderSession()}
              onChangeLayout={workspaceTabs.setLayout}
            />
          )}
          {!isFull && (
            <WorkFleetPulseBar
              hideVisual={isDesktopMainWindow}
              onSelectWorker={handleSelectFleetWorker}
              onOpenGates={openGatesInWork}
              onFleetSnapshot={handleFleetSnapshot}
            />
          )}
          {sessionActionError && (
            <div
              role="alert"
              data-session-action-error=""
              className="flex items-center justify-between gap-2 border-b border-destructive/30 bg-destructive/5 px-3 py-1.5 text-xs text-destructive"
            >
              <span className="[overflow-wrap:anywhere]">{sessionActionError}</span>
              <button
                type="button"
                aria-label={tx("关闭错误", "Dismiss error")}
                onClick={() => setSessionActionError(null)}
                className="flex h-6 w-6 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded text-destructive/80 transition-colors hover:bg-destructive/10 hover:text-destructive focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
          )}
          {(() => {
            const primaryWorkspaceContent = (
              <>
                {selection.kind === "manager" ? (
            <>
              <header aria-label={tx("当前任务", "Current work")} className="flex h-11 shrink-0 items-center gap-1.5 border-b border-border/70 px-3">
                {listButton}
                <div className="flex min-w-0 flex-1 items-center gap-2">
                  {enabledRoster.length > 1 ? (
                    <>
                      <h1 className="sr-only">{activeManagerLabel}</h1>
                      <select
                        data-work-manager-switcher=""
                        aria-label={tx("切换对话对象", "Switch chat target")}
                        value={activeManagerId}
                        onChange={(e) => {
                          const nextId = e.target.value;
                          if (nextId && nextId !== activeManagerId) {
                            openManager(nextId);
                          }
                        }}
                        className="h-8 max-w-[14rem] shrink-0 rounded-md border border-transparent bg-transparent px-1.5 text-sm font-semibold text-foreground transition-colors hover:border-border hover:bg-muted/55 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:h-11"
                      >
                        {enabledRoster.map((item) => (
                          <option key={item.id} value={item.id} className="bg-popover text-popover-foreground">
                            {formatEmployeeDisplayName({ id: item.id, name: item.name }, locale)}
                          </option>
                        ))}
                        {!enabledRoster.some((item) => item.id === activeManagerId) && (
                          <option value={activeManagerId} className="bg-popover text-popover-foreground">
                            {activeManagerLabel}
                          </option>
                        )}
                      </select>
                    </>
                  ) : (
                    <h1 className="truncate text-sm font-semibold text-foreground" title={activeManagerLabel}>{activeManagerLabel}</h1>
                  )}
                  {activeManagerId === "manager" ? (
                    <Badge variant="secondary" data-work-manager-role="secretary" className="h-5 shrink-0 px-1.5 text-[10px]">
                      {tx("协调者", "Coordinator")}
                    </Badge>
                  ) : (
                    <Badge variant="outline" data-work-manager-role="backoffice" className="h-5 shrink-0 px-1.5 text-[10px]">
                      {tx("Bot", "Bot")}
                    </Badge>
                  )}
                  {activeManagerId !== "manager" && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      data-return-to-secretary=""
                      onClick={() => openManager("manager")}
                      className="h-7 shrink-0 gap-1 px-2 text-xs pointer-coarse:h-11"
                    >
                      <ArrowLeft className="h-3 w-3" aria-hidden="true" />
                      <span>{tx("返回秘书", "Back to Secretary")}</span>
                    </Button>
                  )}
                  {currentSessionMeta && (
                    <span className="hidden items-center gap-1.5 truncate rounded-md bg-muted/55 px-2 py-0.5 text-xs text-muted-foreground sm:inline-flex">
                      <span className="truncate max-w-[14rem]">{currentSessionMeta.title}</span>
                      <span className="shrink-0 text-[10px] opacity-75">{channelBadgeLabel(currentSessionMeta.channel, locale)}</span>
                    </span>
                  )}
                  <SessionProjectPicker
                    botId={activeManagerId}
                    sessionKey={resolveSessionKeyForPicker(currentManagerSessionId)}
                    projects={projects}
                    onUpdated={bumpSessions}
                  />
                  {currentSessionMeta?.state === "archived" && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={restoringSession}
                      onClick={() => void handleRestoreHeaderSession(currentSessionMeta.sessionId)}
                      className="h-6 gap-1 px-2 text-[11px]"
                    >
                      <RotateCcw className="h-3 w-3" aria-hidden="true" />
                      {tx("恢复会话", "Restore session")}
                    </Button>
                  )}
                </div>
                <div className="flex shrink-0 items-center gap-0.5">
                  {canArchiveCurrentSession && (
                    <button
                      type="button"
                      disabled={archivingSession}
                      onClick={() => void handleArchiveHeaderSession(currentManagerSessionId)}
                      aria-label={tx("归档会话", "Archive session")}
                      title={tx("归档会话", "Archive session")}
                      className={ICON_BTN}
                    >
                      <Archive className="h-4 w-4" aria-hidden="true" />
                    </button>
                  )}
                  <button
                    type="button"
                    disabled={creatingSession}
                    onClick={() => void handleCreateHeaderSession()}
                    aria-label={tx("新建会话", "New session")}
                    title={tx("新建会话 (N)", "New session (N)")}
                    className={ICON_BTN}
                  >
                    <Plus className="h-4 w-4" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    onClick={() => setQuickSquadOpen(true)}
                    aria-label={tx("快速组队", "Quick squad")}
                    title={tx("快速组队", "Quick squad")}
                    className={ICON_BTN}
                  >
                    <Users className="h-4 w-4" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    onClick={() => setPromptInspectorOpen(true)}
                    aria-label={tx("查看 System & First User Prompt", "Inspect System & First User Prompt")}
                    title={tx("提示词检查器 (System & First User Prompt)", "Prompt Inspector (System & First User Prompt)")}
                    data-open-prompt-inspector=""
                    className={cn(ICON_BTN, promptInspectorOpen && ICON_BTN_ACTIVE)}
                  >
                    <FileCode2 className="h-4 w-4" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    onClick={() => setWorkItemsOpen(true)}
                    aria-label={tx("工作事项", "Work Items")}
                    title={tx("工作事项", "Work Items")}
                    data-open-work-items=""
                    className={cn(ICON_BTN, workItemsOpen && ICON_BTN_ACTIVE)}
                  >
                    <ListChecks className="h-4 w-4" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setBotMailThreadId(null);
                      setBotMailOpen(true);
                    }}
                    aria-label={tx("Bot 异步邮件", "Bot Mail")}
                    title={tx("Bot 异步邮件", "Bot Mail")}
                    data-open-bot-mail=""
                    className={cn(ICON_BTN, botMailOpen && ICON_BTN_ACTIVE)}
                  >
                    <Mail className="h-4 w-4" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setBotRoomId(null);
                      setBotRoomsOpen(true);
                    }}
                    aria-label={tx("多 Bot 协作群", "Bot Group Rooms")}
                    title={tx("多 Bot 协作群", "Bot Group Rooms")}
                    data-open-bot-rooms=""
                    className={cn(ICON_BTN, botRoomsOpen && ICON_BTN_ACTIVE)}
                  >
                    <MessagesSquare className="h-4 w-4" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    onClick={() => setBrainstormOpen(true)}
                    aria-label={tx("多模型脑暴圆桌", "Multi-model brainstorm")}
                    title={tx("多模型脑暴圆桌", "Multi-model brainstorm")}
                    className={ICON_BTN}
                  >
                    <Sparkles className="h-4 w-4" aria-hidden="true" />
                  </button>
                  {managerArtifacts.length > 0 && (
                    <button
                      type="button"
                      onClick={() => setManagerArtifactsOpen((prev) => !prev)}
                      aria-label={managerArtifactsOpen ? tx("关闭画布产物", "Close Artifacts canvas") : tx("打开画布产物", "Open Artifacts canvas")}
                      title={tx(`画布产物 (${managerArtifacts.length})`, `Artifacts (${managerArtifacts.length})`)}
                      aria-pressed={managerArtifactsOpen}
                      className={cn(ICON_BTN, "relative", managerArtifactsOpen && ICON_BTN_ACTIVE)}
                    >
                      <Layers className="h-4 w-4" aria-hidden="true" />
                      <span className="absolute -right-0.5 -top-0.5 rounded-full bg-primary px-1 text-[9px] font-semibold leading-3 text-primary-foreground tabular-nums">
                        {managerArtifacts.length}
                      </span>
                    </button>
                  )}
                  {!isFull && (
                    <button
                      type="button"
                      onClick={toggleAttention}
                      aria-label={attentionCollapsed ? tx("展开待关注栏", "Show attention pane") : tx("收起待关注栏", "Hide attention pane")}
                      title={attentionCollapsed ? tx("展开待关注栏", "Show attention pane") : tx("收起待关注栏", "Hide attention pane")}
                      aria-pressed={!attentionCollapsed}
                      className={cn("hidden xl:flex", ICON_BTN, !attentionCollapsed && ICON_BTN_ACTIVE)}
                    >
                      {attentionCollapsed
                        ? <PanelRightOpen className="h-4 w-4" aria-hidden="true" />
                        : <PanelRightClose className="h-4 w-4" aria-hidden="true" />}
                    </button>
                  )}
                  <WorkFullScreenButton full={isFull} onToggle={handleToggleFull} />
                </div>
              </header>
              <WorkChatFindBar
                open={chatFindOpen && selection.kind === "manager"}
                containerRef={conversationColumn}
                scopeKey={`manager:${activeManagerId}:${selection.sessionId ?? ""}`}
                focusNonce={chatFindFocusNonce}
                onClose={() => setChatFindOpen(false)}
              />
              <ManagerWorkConversation
                managerId={activeManagerId}
                sessionId={selection.sessionId}
                mentions={projectMentions}
                onSessionChange={(nextSid) => openManagerSession(activeManagerId, nextSid)}
                onMessageActivity={bumpSessions}
                onForkFromMessage={handleForkManagerMessage}
                onOpenArtifact={handleOpenManagerArtifact}
                onArtifactsChange={handleManagerArtifactsChange}
              />
            </>
          ) : selection.kind === "specialist" ? (
            <DirectWorkerChatView
              key={`${selection.specialistId}:${selection.projectId ?? ""}`}
              specialistId={selection.specialistId}
              projectId={selection.projectId}
              leadingControl={listButton}
              onBack={() => openManager("manager")}
            />
          ) : selection.kind === "project" ? (() => {
            const activeProjectName = projects?.find((p) => p.project_id === selection.projectId)?.name ?? selection.projectId;
            return (
              <>
                <header aria-label={tx("当前项目", "Current project")} className="flex h-11 shrink-0 items-center gap-1.5 border-b border-border/70 px-3">
                  {listButton}
                  <nav aria-label={tx("项目路径", "Project breadcrumb")} className="flex min-w-0 flex-1 items-center gap-1.5 text-sm">
                    <span className="shrink-0 text-xs text-muted-foreground">{tx("项目", "Projects")}</span>
                    <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground/70" aria-hidden="true" />
                    <span className="min-w-0 truncate font-semibold text-foreground" title={activeProjectName}>{activeProjectName}</span>
                  </nav>
                </header>
                <div data-work-embedded="project" className="min-h-0 flex-1 overflow-y-auto">
                  <ProjectPage
                    key={selection.projectId}
                    sub={selection.projectSub}
                    onNavigate={(nextProjectSub) => onNavigate(`project/${nextProjectSub}`)}
                  />
                </div>
              </>
            );
          })() : selection.kind === "view" ? (() => {
            const embeddedTaskId = selection.page === "tasks" && selection.sub
              ? decodeURIComponent(selection.sub.split("/")[0] ?? "")
              : "";
            const embeddedLabel = EMBEDDED_VIEW_LABELS[selection.page];
            return (
              <>
                <header aria-label={tx("工作台内嵌视图", "Embedded Work view")} className="flex h-11 shrink-0 items-center gap-2 border-b border-border/70 px-3">
                  {listButton}
                  {embeddedTaskId && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      onClick={() => openTask(embeddedTaskId)}
                      className="h-7 shrink-0 px-2 text-xs text-muted-foreground hover:text-foreground"
                    >
                      {tx("← 返回任务对话", "← Back to task conversation")}
                    </Button>
                  )}
                  <span className="min-w-0 flex-1 truncate text-sm font-semibold text-foreground">
                    {tx(embeddedLabel.zh, embeddedLabel.en)}
                  </span>
                </header>
                <div data-work-embedded={selection.page} className="min-h-0 flex-1 overflow-y-auto">
                  {selection.page === "work-items" && (
                    <WorkItemsPage
                      query={selection.query}
                      onQuery={(q) => onNavigate(workViewSub("work-items", "", q))}
                    />
                  )}
                  {selection.page === "automations" && (
                    <AutomationsPage />
                  )}
                  {selection.page === "tasks" && (
                    <TasksPage
                      sub={selection.sub && selection.query ? `${selection.sub}?${selection.query}` : selection.sub}
                      query={selection.sub ? "" : selection.query}
                      onNavigate={(nextSub, nextQuery) => onNavigate(workViewSub("tasks", nextSub, nextQuery ?? ""))}
                    />
                  )}
                  {selection.page === "ledger" && (
                    <LedgerPage
                      query={selection.query}
                      onQuery={(q, replace) => onNavigate(workViewSub("ledger", "", q), replace)}
                    />
                  )}
                  {selection.page === "schedules" && (
                    <SchedulesPage
                      sub={selection.sub}
                      query={selection.query}
                      onNavigate={(nextSub, nextQuery) => onNavigate(workViewSub("schedules", nextSub, nextQuery ?? ""))}
                    />
                  )}
                  {selection.page === "gates" && (
                    <div className="p-6">
                      <GatesPage
                        query={selection.query}
                        onQuery={(q) => onNavigate(workViewSub("gates", "", q))}
                      />
                    </div>
                  )}
                  {selection.page === "history" && (
                    <AgentHistoryPage sub={selection.sub} query={selection.query} />
                  )}
                  {selection.page === "dashboard" && (
                    <div className="p-6"><DashboardPage onNavigate={onNavigate} /></div>
                  )}
                  {selection.page === "messages" && (
                    <div className="p-6"><MessageStreamPage query={selection.query} /></div>
                  )}
                  {selection.page === "memory" && (
                    <MemoryPage sub={selection.sub} onNavigate={(nextSub) => onNavigate(workViewSub("memory", nextSub))} />
                  )}
                  {selection.page === "intents" && (
                    <IntentsPage />
                  )}
                  {selection.page === "incidents" && (
                    <IncidentsPage />
                  )}
                </div>
              </>
            );
          })() : !selected ? (
            <div className="flex min-h-0 flex-1 flex-col">
              {listButton && <div className="flex h-11 shrink-0 items-center border-b border-border/70 px-3">{listButton}</div>}
              <div className="min-h-0 flex-1 overflow-y-auto p-4">
                <header aria-label={tx("当前任务", "Current task")} className="space-y-3">
                  {isFull && (
                    <div className="flex justify-end">
                      <WorkFullScreenButton full={isFull} onToggle={handleToggleFull} />
                    </div>
                  )}
                  {detail.id !== taskId || !detail.error ? <p role="status">{tx("正在加载任务…", "Loading task…")}</p>
                    : detail.missing ? <PlannerWorkConversation taskId={taskId} missing />
                      : <div role="alert"><p className="[overflow-wrap:anywhere]">{detail.error}</p><Button variant="outline" onClick={() => setRetry(n => n + 1)}>{tx("重试", "Retry")}</Button></div>}
                </header>
              </div>
            </div>
          ) : (
            <>
              <header aria-label={tx("当前任务", "Current task")} className="shrink-0 space-y-1 border-b border-border/70 px-4 py-2">
                <div className="flex min-w-0 items-center gap-1.5">
                  {listButton}
                  <h1 className="min-w-0 flex-1 truncate text-sm font-semibold" title={heading}>{heading}</h1>
                  <TaskStatusMark status={selected.status} label={workStatusLabel(selected.status, locale)} />
                  <div className="flex shrink-0 items-center gap-0.5">
                    {!isFull && (
                      <>
                        <button
                          type="button"
                          onClick={() => setQuickSquadOpen(true)}
                          aria-label={tx("快速组队", "Quick squad")}
                          title={tx("快速组队", "Quick squad")}
                          className={ICON_BTN}
                        >
                          <Users className="h-4 w-4" aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          onClick={() => setBrainstormOpen(true)}
                          aria-label={tx("多模型脑暴圆桌", "Multi-model brainstorm room")}
                          title={tx("多模型脑暴圆桌", "Multi-model brainstorm room")}
                          className={ICON_BTN}
                        >
                          <Sparkles className="h-4 w-4" aria-hidden="true" />
                        </button>
                      </>
                    )}
                    {!isUnstartedTask(selected.status) && !awaitingTaskWorkspace(selected.status) && (
                      <>
                        {hasDesktopTerminal && taskTerminalCwd && (
                          <button
                            type="button"
                            aria-label={tx("内置终端", "Built-in terminal")}
                            title={tx("内置终端 (⌘J)", "Built-in terminal (⌘J)")}
                            aria-pressed={terminalOpen}
                            onClick={() => setTerminalOpen((prev) => !prev)}
                            className={cn(ICON_BTN, terminalOpen && ICON_BTN_ACTIVE)}
                          >
                            <Terminal className="h-4 w-4" aria-hidden="true" />
                          </button>
                        )}
                        <button
                          type="button"
                          aria-label={splitOpen ? tx("关闭双栏分屏", "Close split inspector") : tx("双栏分屏检查器", "Split inspector")}
                          title={splitOpen ? tx("关闭双栏分屏", "Close split inspector") : tx("双栏分屏检查器", "Split inspector")}
                          aria-pressed={splitOpen}
                          onClick={toggleSplitMode}
                          className={cn(ICON_BTN, splitOpen && ICON_BTN_ACTIVE)}
                        >
                          <Columns2 className="h-4 w-4" aria-hidden="true" />
                        </button>
                      </>
                    )}
                    {!isFull && (threeColumns ? (
                      <button
                        type="button"
                        aria-label={rightCollapsed ? tx("展开任务详情", "Show task details") : tx("收起任务详情", "Hide task details")}
                        title={rightCollapsed ? tx("展开任务详情", "Show task details") : tx("收起任务详情", "Hide task details")}
                        aria-expanded={!rightCollapsed}
                        onClick={() => collapseRight(!rightCollapsed)}
                        className={cn(ICON_BTN, !rightCollapsed && ICON_BTN_ACTIVE)}
                      >
                        {rightCollapsed
                          ? <PanelRightOpen className="h-4 w-4" aria-hidden="true" />
                          : <PanelRightClose className="h-4 w-4" aria-hidden="true" />}
                      </button>
                    ) : (
                      <button
                        ref={panelOpener}
                        type="button"
                        aria-haspopup="dialog"
                        aria-expanded={detailOpen}
                        aria-label={tx("展开任务详情", "Show task details")}
                        title={tx("任务详情", "Task details")}
                        onClick={() => openDrawer("detail")}
                        className={cn(ICON_BTN, detailOpen && ICON_BTN_ACTIVE)}
                      >
                        <PanelRightOpen className="h-4 w-4" aria-hidden="true" />
                      </button>
                    ))}
                    <WorkFullScreenButton full={isFull} onToggle={handleToggleFull} />
                  </div>
                </div>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    {selected.project_name && !(projects && projects.length > 0) && (
                      <p className="max-w-[14rem] truncate text-xs text-muted-foreground" title={selected.project_name}>
                        {selected.project_name}
                      </p>
                    )}
                    <SessionProjectPicker
                      botId={selected.manager_id || "manager"}
                      sessionKey={resolveSessionKeyForPicker(null, taskId)}
                      initialProjectId={selected.project_id}
                      projects={projects}
                      onUpdated={() => {
                        refreshDetail();
                        bumpSessions();
                      }}
                    />
                    <a
                      className={`${LINK} block max-w-full truncate`}
                      title={`#tasks/${taskId}`}
                      href={`#tasks/${encodeURIComponent(taskId)}`}
                      data-work-nav-self=""
                      onClick={(event) => {
                        if (!isPlainClick(event)) return;
                        event.preventDefault();
                        onNavigate(workViewSub("tasks", encodeURIComponent(taskId)));
                      }}
                    >
                      {tx("打开任务页面", "Open task page")}
                    </a>
                    {isEmployeeMode && (
                      <a
                        className={cn(LINK, "inline-flex shrink-0 items-center gap-1 pointer-coarse:min-h-11")}
                        data-work-trace-link=""
                        title={tx("查看 Bot 运行树与执行轨迹", "Inspect Bot run tree & Agent Traces")}
                        href={`#tasks/${encodeURIComponent(taskId)}?tab=run-tree`}
                        data-work-nav-self=""
                        onClick={(event) => {
                          if (!isPlainClick(event)) return;
                          event.preventDefault();
                          onNavigate(workViewSub("tasks", encodeURIComponent(taskId), "tab=run-tree"));
                        }}
                      >
                        <Network className="h-3 w-3 shrink-0" aria-hidden="true" />
                        <span>{tx("追踪", "Trace")}</span>
                      </a>
                    )}
                    {isArchivableTaskStatus(selected.status) && (
                      <div className="inline-flex flex-wrap items-center gap-1.5">
                        {isUnstartedTask(selected.status) && (
                          <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] font-medium text-muted-foreground">
                            {tx("未启动草稿", "Unstarted draft")}
                          </span>
                        )}
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={draftActionBusy !== null || controlBusy}
                          onClick={() => void handleArchiveSelectedDraft()}
                          className="h-6 gap-1 px-2 text-[11px]"
                        >
                          <Archive className="h-3 w-3" aria-hidden="true" />
                          {draftActionBusy === "archive" ? tx("归档中…", "Archiving…") : tx("归档", "Archive")}
                        </Button>
                        {confirmingHeaderDelete && !isUnstartedTask(selected.status) ? (
                          <>
                            <Button
                              type="button"
                              variant="destructive"
                              size="sm"
                              disabled={draftActionBusy !== null || controlBusy}
                              onClick={() => void handleDeleteSelectedDraft()}
                              className="h-6 px-2 text-[11px]"
                            >
                              {draftActionBusy === "delete" ? tx("删除中…", "Deleting…") : tx("确认删除", "Confirm delete")}
                            </Button>
                            <Button
                              type="button"
                              variant="outline"
                              size="sm"
                              disabled={draftActionBusy !== null}
                              onClick={() => setConfirmingHeaderDelete(false)}
                              className="h-6 px-2 text-[11px]"
                            >
                              {tx("取消", "Cancel")}
                            </Button>
                          </>
                        ) : (
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            disabled={draftActionBusy !== null || controlBusy}
                            onClick={() => {
                              if (isUnstartedTask(selected.status)) {
                                void handleDeleteSelectedDraft();
                              } else {
                                setDraftActionError(null);
                                setConfirmingHeaderDelete(true);
                              }
                            }}
                            className="h-6 gap-1 px-2 text-[11px] text-destructive hover:text-destructive"
                          >
                            <Trash2 className="h-3 w-3" aria-hidden="true" />
                            {draftActionBusy === "delete"
                              ? tx("删除中…", "Deleting…")
                              : isUnstartedTask(selected.status)
                                ? tx("删除草稿", "Delete draft")
                                : tx("删除", "Delete")}
                          </Button>
                        )}
                      </div>
                    )}
                  </div>
                  {!isUnstartedTask(selected.status) && !awaitingTaskWorkspace(selected.status) && (
                    <div role="tablist" aria-label={tx("任务工作区视图", "Task workspace views")} className="inline-flex max-w-full overflow-x-auto rounded-lg border border-border/70 bg-muted/40 p-0.5 [scrollbar-width:none]">
                      <button
                        type="button"
                        role="tab"
                        aria-selected={!splitOpen && taskCenterTab === "conversation"}
                        onClick={() => selectCenterView("conversation")}
                        className={`shrink-0 whitespace-nowrap rounded-md px-2 py-0.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring ${!splitOpen && taskCenterTab === "conversation" ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        {tx("对话", "Conversation")}
                      </button>
                      <button
                        type="button"
                        role="tab"
                        data-work-tab="trace"
                        aria-selected={splitOpen ? splitTab === "trace" : taskCenterTab === "trace"}
                        onClick={() => selectCenterView("trace")}
                        className={`shrink-0 whitespace-nowrap rounded-md px-2 py-0.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring ${(splitOpen ? splitTab === "trace" : taskCenterTab === "trace") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        {tx("轨迹", "Trace")}
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={splitOpen ? splitTab === "diff" : taskCenterTab === "diff"}
                        onClick={() => selectCenterView("diff")}
                        className={`shrink-0 whitespace-nowrap rounded-md px-2 py-0.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring ${(splitOpen ? splitTab === "diff" : taskCenterTab === "diff") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        {tx("代码改动", "Diff")}
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={splitOpen ? splitTab === "files" : taskCenterTab === "files"}
                        onClick={() => selectCenterView("files")}
                        className={`shrink-0 whitespace-nowrap rounded-md px-2 py-0.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring ${(splitOpen ? splitTab === "files" : taskCenterTab === "files") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        {tx("文件", "Files")}
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={splitOpen ? splitTab === "artifacts" : taskCenterTab === "artifacts"}
                        onClick={() => selectCenterView("artifacts")}
                        className={`inline-flex shrink-0 whitespace-nowrap items-center gap-1 rounded-md px-2 py-0.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring ${(splitOpen ? splitTab === "artifacts" : taskCenterTab === "artifacts") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        <span>{tx("画布产物", "Artifacts")}</span>
                        {taskArtifacts.length > 0 && (
                          <span className="rounded-full bg-primary/15 px-1.5 py-0 text-[10px] font-semibold tabular-nums text-primary">
                            {taskArtifacts.length}
                          </span>
                        )}
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={splitOpen ? splitTab === "preview" : taskCenterTab === "preview"}
                        onClick={() => selectCenterView("preview")}
                        className={`shrink-0 whitespace-nowrap rounded-md px-2 py-0.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring ${(splitOpen ? splitTab === "preview" : taskCenterTab === "preview") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        {tx("预览", "Preview")}
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={splitOpen ? splitTab === "git_pr" : taskCenterTab === "git_pr"}
                        onClick={() => selectCenterView("git_pr")}
                        className={`shrink-0 whitespace-nowrap rounded-md px-2 py-0.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring ${(splitOpen ? splitTab === "git_pr" : taskCenterTab === "git_pr") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        Git &amp; PR
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={splitOpen ? splitTab === "room" : taskCenterTab === "room"}
                        onClick={() => selectCenterView("room")}
                        className={`shrink-0 whitespace-nowrap rounded-md px-2 py-0.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring ${(splitOpen ? splitTab === "room" : taskCenterTab === "room") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        {tx("协作室", "Room")}
                      </button>
                    </div>
                  )}
                </div>
                {(isEmployeeMode || liveWorkers.length > 0) && (splitOpen || taskCenterTab === "conversation") && (
                  <div
                    data-live-workers-strip=""
                    aria-label={tx("活 Worker 席位", "Live Worker seats")}
                    className="flex flex-wrap items-center gap-1.5 pt-1"
                  >
                    {liveWorkers.length > 0 && (
                      <button
                        type="button"
                        data-live-worker-coordinator-pill=""
                        data-live-worker-back-thread={selectedLiveWorker ? "" : undefined}
                        aria-pressed={!selectedLiveWorker}
                        onClick={() => setSelectedLiveWorkerId(null)}
                        className={cn(
                          "inline-flex shrink-0 items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                          !selectedLiveWorker
                            ? "border-primary/40 bg-primary/12 text-primary"
                            : "border-border/70 bg-muted/45 text-muted-foreground hover:bg-accent hover:text-foreground",
                        )}
                      >
                        {selectedLiveWorker ? (
                          <ArrowLeft className="h-3 w-3 shrink-0" aria-hidden="true" />
                        ) : (
                          <Bot className="h-3 w-3 shrink-0" aria-hidden="true" />
                        )}
                        <span>{taskCoordinatorLabel}</span>
                      </button>
                    )}
                    {liveWorkers.map((worker) => {
                      const activeSeat = selectedLiveWorker?.dispatch_id === worker.dispatch_id;
                      const pillStatus =
                        worker.role_kind === "review" && worker.review_mode === "async"
                          ? tx("异步跟审", "Async Shadow")
                          : liveWorkerStateLabel(worker.state, locale);
                      const hasSeatConcern = Boolean(
                        liveWorkersConsensus?.open_concerns.some(
                          (c) => c.from === worker.seat_key || c.to.includes(worker.seat_key),
                        ),
                      );
                      const isSeatAgreed = Boolean(
                        !hasSeatConcern
                        && worker.state !== "working"
                        && worker.state !== "starting"
                        && liveWorkersConsensus?.agreed_seats.includes(worker.seat_key),
                      );
                      return (
                        <button
                          key={worker.dispatch_id}
                          type="button"
                          data-live-worker-pill={worker.seat_key}
                          aria-pressed={activeSeat}
                          onClick={() =>
                            setSelectedLiveWorkerId((prev) =>
                              prev === worker.dispatch_id ? null : worker.dispatch_id,
                            )
                          }
                          className={cn(
                            "inline-flex shrink-0 items-center gap-1.5 rounded-md border px-2 py-0.5 text-[11px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                            activeSeat
                              ? "border-primary/40 bg-primary/12 text-primary"
                              : "border-border/70 bg-card/60 text-foreground/85 hover:bg-accent hover:text-foreground",
                          )}
                        >
                          <LiveWorkerStateIndicator state={worker.state} />
                          <Cpu className="h-3 w-3 shrink-0 opacity-65" aria-hidden="true" />
                          <span className="font-mono">{worker.seat_key}</span>
                          <span aria-hidden="true" className="text-muted-foreground">·</span>
                          <span className="text-muted-foreground">{pillStatus}</span>
                          {hasSeatConcern ? (
                            <AlertTriangle
                              className="h-3 w-3 shrink-0 text-warning"
                              aria-hidden="true"
                              data-seat-consensus-concern=""
                            />
                          ) : isSeatAgreed ? (
                            <CheckCircle2
                              className="h-3 w-3 shrink-0 text-success"
                              aria-hidden="true"
                              data-seat-consensus-agreed=""
                            />
                          ) : null}
                        </button>
                      );
                    })}
                    {liveWorkersConsensus && (
                      <ConsensusStatusBadge consensus={liveWorkersConsensus} inlineWithSeats />
                    )}
                    <LiveWorkerReviewToggle
                      taskId={taskId}
                      reviewEnabled={liveWorkersReviewEnabled}
                      globalReviewEnabled={liveWorkersGlobalReviewEnabled}
                      onReviewChanged={handleReviewChanged}
                      onNotice={setLiveWorkersNotice}
                      onError={setLiveWorkersError}
                    />
                    {idleLiveWorkerCount > 0 && (
                      <button
                        type="button"
                        data-release-idle-workers=""
                        disabled={releasingIdleWorkers}
                        onClick={() => void handleReleaseIdleWorkers()}
                        className="inline-flex shrink-0 items-center gap-1 rounded-md border border-border/70 bg-background px-2 py-0.5 text-[11px] text-muted-foreground transition-colors hover:bg-accent hover:text-destructive disabled:opacity-45 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                      >
                        <OctagonX className="h-3 w-3" aria-hidden="true" />
                        <span>
                          {tx(
                            `释放空闲 (${idleLiveWorkerCount})`,
                            `Release idle (${idleLiveWorkerCount})`,
                          )}
                        </span>
                      </button>
                    )}
                  </div>
                )}
                {liveWorkersError && (
                  <div
                    role="alert"
                    data-live-workers-error=""
                    className="flex items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-2.5 py-1 text-xs text-destructive"
                  >
                    <span className="[overflow-wrap:anywhere]">{liveWorkersError}</span>
                    <div className="flex shrink-0 items-center gap-1">
                      <button
                        type="button"
                        data-live-workers-retry=""
                        onClick={() => {
                          setLiveWorkersError(null);
                          bumpLiveWorkers();
                        }}
                        className="rounded px-1.5 py-0.5 text-[11px] font-medium underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                      >
                        {tx("重试", "Retry")}
                      </button>
                      <button
                        type="button"
                        aria-label={tx("关闭错误", "Dismiss error")}
                        onClick={() => setLiveWorkersError(null)}
                        className="rounded p-0.5 hover:bg-destructive/15 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                      >
                        <X className="h-3 w-3" aria-hidden="true" />
                      </button>
                    </div>
                  </div>
                )}
                {liveWorkersNotice && (
                  <div
                    role="status"
                    data-live-workers-notice=""
                    className="flex items-center justify-between gap-2 rounded-md border border-primary/25 bg-primary/10 px-2.5 py-1 text-xs text-foreground"
                  >
                    <span className="[overflow-wrap:anywhere]">{liveWorkersNotice}</span>
                    <button
                      type="button"
                      aria-label={tx("关闭提示", "Dismiss notice")}
                      onClick={() => setLiveWorkersNotice(null)}
                      className="rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                    >
                      <X className="h-3 w-3" aria-hidden="true" />
                    </button>
                  </div>
                )}
                {stepAgents.length > 0 && (splitOpen || taskCenterTab === "conversation") && (
                  <div role="tablist" aria-label={tx("任务智能体会话", "Task agent sessions")} className="flex items-center gap-1.5 overflow-x-auto whitespace-nowrap pt-0.5 [scrollbar-width:thin]">
                    <button
                      type="button"
                      role="tab"
                      aria-selected={!selectedStepAgent}
                      onClick={() => openTaskAgent(taskId)}
                      className={`shrink-0 rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${!selectedStepAgent ? "bg-primary/12 text-primary" : "bg-muted/50 text-muted-foreground hover:bg-accent hover:text-foreground"}`}
                    >
                      {isEmployeeMode ? taskCoordinatorLabel : tx("规划者会话", "Planner session")}
                    </button>
                    {stepAgents.map((agent) => {
                      const activeTab = selectedStepAgent?.id === agent.id;
                      return (
                        <button
                          key={agent.id}
                          type="button"
                          role="tab"
                          aria-selected={activeTab}
                          onClick={() => openTaskAgent(taskId, agent.id)}
                          className={`shrink-0 rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${activeTab ? "bg-primary/12 text-primary" : "bg-muted/50 text-muted-foreground hover:bg-accent hover:text-foreground"}`}
                        >
                          {taskAgentShortLabel(agent, locale)}
                        </button>
                      );
                    })}
                  </div>
                )}
                {gateError && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{gateError}</p>}
                {draftActionError && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{draftActionError}</p>}
                {detail.error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{tx("任务刷新失败：", "Failed to refresh task:")} {detail.error}</p>}
              </header>
              {draftControls && <WorkControls key={taskId} task={selected} onRefresh={refreshDetail}
                disabled={draftSaving} compact onResult={onControlResult} onDeleted={() => { bumpTasks(); openManager("manager"); }} />}
              <WorkChatFindBar
                open={chatFindOpen && inConversationView && selection.kind === "task"}
                containerRef={taskConversationPaneRef}
                scopeKey={`task:${taskId}:${selectedLiveWorker?.dispatch_id ?? selectedStepAgent?.id ?? ""}`}
                focusNonce={chatFindFocusNonce}
                onClose={() => setChatFindOpen(false)}
              />
              <div ref={conversation} data-work-detail="" className="flex min-h-0 min-w-0 flex-1 flex-col">
                <div data-work-now="" className="shrink-0 max-h-[36dvh] overflow-y-auto empty:hidden border-b border-border px-4" />
                {(() => {
                  const conversationContent = selectedLiveWorker ? (
                    <LiveWorkerPanel
                      key={selectedLiveWorker.dispatch_id}
                      taskId={taskId}
                      worker={selectedLiveWorker}
                      projectId={selected.project_id}
                      onWorkerUpdated={(updated) => {
                        setLiveWorkers((prev) =>
                          prev.map((w) => (w.dispatch_id === updated.dispatch_id ? updated : w)),
                        );
                      }}
                      onWorkersChanged={bumpLiveWorkers}
                    />
                  ) : selectedStepAgent ? (
                    <WorkAgentTranscript
                      taskId={taskId}
                      botId={selected.manager_id || "manager"}
                      agent={selectedStepAgent}
                      canSendToPlanner={Boolean(plannerAgent?.can_send)}
                      onSentToPlanner={() => openTaskAgent(taskId)}
                    />
                  ) : isUnstartedTask(selected.status) ? (
                    <div className="min-h-0 flex-1 overflow-y-auto">
                      <WorkDraft key={taskId} task={selected} onRefresh={refreshDetail} disabled={controlBusy} onBusy={setDraftSaving} />
                    </div>
                  ) : isEmployeeMode || globalMode === "task" ? (
                    <TaskWorkConversation
                      key={taskId}
                      taskId={taskId}
                      detail={selected}
                      task={selected}
                      liveWorkers={liveWorkers.filter((w) => w.task_id === taskId)}
                      onGateChanged={onGateChanged}
                      mentions={projectMentions}
                      onOpenArtifact={handleOpenTaskArtifact}
                      onArtifactsChange={handleTaskArtifactsChange}
                    />
                  ) : !globalMode ? (
                    <p role="status" className="p-4">{tx("正在检查对话可用性", "Checking conversation availability…")}</p>
                  ) : (
                    <PlannerWorkConversation
                      key={taskId}
                      taskId={taskId}
                      detail={selected}
                      task={selected}
                      liveWorkers={liveWorkers.filter((w) => w.task_id === taskId)}
                      onGateChanged={onGateChanged}
                      onOpenArtifact={handleOpenTaskArtifact}
                      onArtifactsChange={handleTaskArtifactsChange}
                    />
                  );
                  const conversationPane = (
                    <div ref={taskConversationPaneRef} className="flex min-h-0 min-w-0 flex-1 flex-col">
                      {conversationContent}
                    </div>
                  );

                  const renderInspector = (tab: WorkSplitInspectorTab) => {
                    if (tab === "trace") {
                      return (
                        <div data-work-trace-panel="" className="h-full overflow-y-auto">
                          <RunTree
                            taskId={taskId}
                            refreshKey={`${selected.updated_at}:${liveWorkersRefreshToken}`}
                          />
                        </div>
                      );
                    }
                    if (tab === "diff") {
                      return (
                        <WorkDiffViewer
                          taskId={taskId}
                          worktreeKey={selectedLiveWorker?.work_dir || taskTerminalCwd || null}
                          dispatchId={selectedLiveWorker?.dispatch_id ?? null}
                          initialPath={diffFocusPath}
                          dispatchMode={isEmployeeMode || globalMode === "task" ? "task" : "planner"}
                          onSentToAgent={() => { if (!splitOpen) setTaskCenterTab("conversation"); }}
                          onWorktreeSummaryChange={(summary) => {
                            setWorkbenchPaletteContext({
                              worktreeKey: summary.worktreeKey,
                              branch: summary.branch,
                              changedFiles: summary.files,
                            });
                          }}
                        />
                      );
                    }
                    if (tab === "files") {
                      return <WorkFileExplorer taskId={taskId} onReferencePath={appendToTaskComposer} />;
                    }
                    if (tab === "artifacts") {
                      return (
                        <WorkArtifactsCanvas
                          artifacts={taskArtifacts}
                          selectedArtifactId={focusedTaskArtifact?.id}
                          selectedVersion={focusedTaskArtifact?.version}
                          onSelectArtifact={(id, version) => setFocusedTaskArtifact({ id, version })}
                          onSendRevision={appendToTaskComposer}
                          taskId={taskId}
                          projectId={selected?.project_id ?? null}
                        />
                      );
                    }
                    if (tab === "git_pr") {
                      return (
                        <WorkGitPrPanel
                          taskId={taskId}
                          projectId={selected.project_id}
                          dispatchMode={isEmployeeMode || globalMode === "task" ? "task" : "planner"}
                          onSentToAgent={() => { if (!splitOpen) setTaskCenterTab("conversation"); }}
                        />
                      );
                    }
                    if (tab === "room") {
                      return <WorkRoomPanel taskId={taskId} task={selected} />;
                    }
                    return <WorkLivePreview taskId={taskId} onInsertElementContext={appendToTaskComposer} />;
                  };

                  if (splitOpen && !isUnstartedTask(selected.status) && !awaitingTaskWorkspace(selected.status)) {
                    return (
                      <WorkSplitPane
                        taskId={taskId}
                        left={conversationPane}
                        activeTab={splitTab}
                        tabBadges={{ artifacts: taskArtifacts.length }}
                        onTabChange={(next) => {
                          setSplitTab(next);
                          if (taskId) writeWorkSplitState(taskId, { tab: next });
                        }}
                        onClose={() => {
                          setSplitOpen(false);
                          if (taskId) writeWorkSplitState(taskId, { open: false });
                        }}
                        renderRight={renderInspector}
                      />
                    );
                  }
                  if (taskCenterTab === "trace" || taskCenterTab === "diff" || taskCenterTab === "files" || taskCenterTab === "artifacts" || taskCenterTab === "preview" || taskCenterTab === "git_pr" || taskCenterTab === "room") {
                    return renderInspector(taskCenterTab);
                  }
                  return conversationPane;
                })()}
              </div>
            </>
          )}
              </>
            );
            if (secondaryIdePanes.length === 0) {
              return primaryWorkspaceContent;
            }
            return (
              <div
                data-work-ide-grid={workspaceTabs.layout}
                className={
                  workspaceTabs.layout === "grid-4"
                    ? "grid min-h-0 flex-1 grid-cols-1 auto-rows-fr gap-px overflow-hidden bg-border/70 lg:grid-cols-2"
                    : "grid min-h-0 flex-1 grid-cols-1 auto-rows-fr divide-y divide-border/70 overflow-hidden lg:grid-cols-2 lg:divide-x lg:divide-y-0"
                }
              >
                <div
                  data-work-ide-primary-pane=""
                  className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-background ring-1 ring-inset ring-primary/30"
                >
                  {primaryWorkspaceContent}
                </div>
                {secondaryIdePanes.map((secTab) => (
                  <WorkSecondaryPane
                    key={secTab.id}
                    tab={secTab}
                    globalMode={globalMode}
                    onFocusTab={(tab) => handleSelectIdeTab(tab)}
                    onCloseTab={handleCloseIdeTab}
                  />
                ))}
              </div>
            );
          })()}
          {hasDesktopTerminal && (
            <WorkTerminalDrawer
              cwd={effectiveTerminalCwd}
              taskId={taskId}
              open={Boolean(
                terminalOpen
                && effectiveTerminalCwd
                && (selection.kind !== "task"
                  || (selected && !isUnstartedTask(selected.status) && !awaitingTaskWorkspace(selected.status))),
              )}
              onClose={() => setTerminalOpen(false)}
              resumeCommand={taskResumeCommand || buildCliResumeCommand(profileSnapshot?.effective?.runtime, null)}
            />
          )}
        </div>
        {selection.kind === "manager" && managerArtifactsOpen && !isFull && (
          <aside
            aria-label={tx("画布产物", "Artifacts canvas")}
            className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden border-t border-border bg-background xl:border-l xl:border-t-0"
          >
            <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/80 bg-muted/25 px-3 py-1.5">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-foreground">
                <Layers className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                <span>{tx("画布产物", "Artifacts")}</span>
                {managerArtifacts.length > 0 && (
                  <span className="rounded-full bg-primary/15 px-1.5 py-0 text-[10px] font-semibold tabular-nums text-primary">
                    {managerArtifacts.length}
                  </span>
                )}
              </span>
              <button
                type="button"
                aria-label={tx("关闭画布产物", "Close Artifacts canvas")}
                onClick={() => setManagerArtifactsOpen(false)}
                className="flex h-6 w-6 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                <PanelRightClose className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
            <WorkArtifactsCanvas
              artifacts={managerArtifacts}
              selectedArtifactId={focusedManagerArtifact?.id}
              selectedVersion={focusedManagerArtifact?.version}
              onSelectArtifact={(id, version) => setFocusedManagerArtifact({ id, version })}
              onSendRevision={appendToManagerComposer}
            />
          </aside>
        )}
        {showAttention && <WorkAttention hidden={isFull} />}
      </div>
      {threeColumns && selected && !rightCollapsed && !isFull && (
        <ColumnHandle label={tx("调整右栏宽度", "Resize right pane")} edge="right" value={fitted.rightRem} min={Math.min(WORK_RIGHT_COLUMN.min, rightMax)} max={rightMax} onChange={next => commitColumn("right", next)} />
      )}
      {threeColumns && selected && !rightCollapsed && (
        <aside
          aria-label={tx("任务详情", "Task details")}
          hidden={isFull || undefined}
          inert={isFull || undefined}
          className={isFull ? "hidden" : "flex min-h-0 shrink-0 flex-col overflow-y-auto border-l border-border/70"}
          style={{ width: `${fitted.rightRem}rem` }}
        >
          <div className="flex h-11 shrink-0 items-center justify-between border-b border-border/70 px-3">
            <span className="text-xs font-medium text-muted-foreground">{tx("任务详情", "Task details")}</span>
            <button
              type="button"
              aria-expanded={true}
              aria-label={tx("收起任务详情", "Hide task details")}
              title={tx("收起任务详情", "Hide task details")}
              onClick={() => collapseRight(true)}
              className={ICON_BTN}
            >
              <PanelRightClose className="h-4 w-4" aria-hidden="true" />
            </button>
          </div>
          {detailBody}
        </aside>
      )}
      {detailOpen && selected && !isFull && (
        <aside ref={panelRef} aria-label={tx("任务详情", "Task details")} role="dialog" aria-modal="true"
          onKeyDown={event => trapTab(event, panelRef.current)}
          className={`fixed inset-y-0 right-0 flex min-h-0 flex-col overflow-y-auto border-l border-border bg-background ${listInFlow ? "w-[min(24rem,calc(100vw-3rem))]" : "w-[min(20rem,calc(100vw-3rem))]"}`}
          style={{ zIndex: drawerZ("detail") }}>
          <div className="shrink-0 border-b border-border p-3"><Button type="button" variant="outline" onClick={() => closeDrawer("detail")}>{tx("关闭任务详情", "Close task details")}</Button></div>
          {detailBody}
        </aside>
      )}
      <WorkSwitcher open={switcher && finder} onClose={closeSwitcher} onOpen={openTask} restore={restore} />
      <WorkQuickSquadModal
        open={quickSquadOpen}
        onClose={() => setQuickSquadOpen(false)}
        projects={projects ?? []}
        preferredProjectId={preferredProjectId}
        onLaunched={(newTaskId) => {
          setQuickSquadOpen(false);
          openTask(newTaskId);
        }}
      />
      <WorkBrainstormModal
        open={brainstormOpen}
        onClose={() => setBrainstormOpen(false)}
        projects={projects ?? []}
        preferredProjectId={selected?.project_id ?? null}
        onOpenTask={(newTaskId) => {
          setBrainstormOpen(false);
          openTask(newTaskId);
        }}
      />
      <WorkItemsDrawer
        open={workItemsOpen}
        onClose={() => setWorkItemsOpen(false)}
        onOpenBotMail={(threadId) => {
          setWorkItemsOpen(false);
          setBotMailThreadId(threadId);
          setBotMailOpen(true);
        }}
        onOpenBotRoom={(roomId) => {
          setWorkItemsOpen(false);
          setBotRoomId(roomId);
          setBotRoomsOpen(true);
        }}
      />
      <BotMailDrawer
        open={botMailOpen}
        initialThreadId={botMailThreadId}
        onClose={() => setBotMailOpen(false)}
        onOpenWorkItem={() => {
          setBotMailOpen(false);
          setWorkItemsOpen(true);
        }}
      />
      <SessionPromptInspectorDrawer
        open={promptInspectorOpen}
        onClose={() => setPromptInspectorOpen(false)}
        botId={activeManagerId}
        sessionKey={selection.kind === "manager" ? resolveSessionKeyForPicker(selection.sessionId) : undefined}
      />
      <BotGroupRoomPanel
        open={botRoomsOpen}
        initialRoomId={botRoomId}
        onClose={() => setBotRoomsOpen(false)}
        onOpenWorkItem={() => {
          setBotRoomsOpen(false);
          setWorkItemsOpen(true);
        }}
      />
      <WorkShortcutsHelpDialog
        open={shortcutsHelpOpen}
        onClose={() => setShortcutsHelpOpen(false)}
      />
    </div>
  );
}
