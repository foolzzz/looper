import { useCallback, useEffect, useLayoutEffect, useRef, useState, type MouseEvent as ReactMouseEvent } from "react";
import { Archive, ChevronRight, Columns2, Maximize2, Minimize2, PanelLeftOpen, PanelRightClose, PanelRightOpen, Plus, RotateCcw, Sparkles, Terminal, Trash2, Users } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ManagerWorkConversation, PlannerWorkConversation, TaskWorkConversation, type WorkPaneMessage } from "@/components/work-conversation";
import { WorkAttention } from "@/components/work-attention";
import { WorkCollapsibleSection } from "@/components/work-collapsible-section";
import {
  channelBadgeLabel,
  createNewAgentSession,
  digitalEmployeeDisplayName,
  fetchManagerRoster,
  fetchUnifiedManagerSessions,
  restoreOperatorSession,
  type ManagerRosterItem,
  type UnifiedManagerSession,
} from "@/components/work-agent-sessions";
import { WorkAgentTranscript, taskAgentShortLabel } from "@/components/work-agent-transcript";
import { WorkDiffViewer } from "@/components/work-diff-viewer";
import { WorkFileExplorer } from "@/components/work-file-explorer";
import { WorkGitPrPanel } from "@/components/work-git-pr-panel";
import { WorkLivePreview } from "@/components/work-live-preview";
import { WorkBrainstormModal } from "@/components/work-brainstorm-modal";
import { WorkQuickSquadModal } from "@/components/work-quick-squad-modal";
import { WorkRoomPanel } from "@/components/work-room-panel";
import {
  readWorkSplitState,
  WorkSplitPane,
  writeWorkSplitState,
  type WorkSplitInspectorTab,
} from "@/components/work-split-pane";
import { WorkTerminalDrawer, buildCliResumeCommand, getDesktopTerminalBridge } from "@/components/work-terminal-drawer";
import { DesktopApprovalBanner } from "@/components/desktop-approval-banner";
import { WorkList } from "@/components/work-list";
import { isPlainClick } from "@/components/work-row";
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
import { startPolling } from "@/lib/polling";
import { callV1, V1Error } from "@/lib/v1";
import { errorText } from "@/lib/use-action";
import { TasksPage, TaskStatusMark } from "@/pages/tasks";
import { DashboardPage } from "@/pages/dashboard";
import { ProjectPage } from "@/pages/project";
import { LedgerPage } from "@/pages/ledger";
import { SchedulesPage } from "@/pages/schedules";
import { GatesPage } from "@/pages/gates";
import { AgentHistoryPage } from "@/pages/agent-history";
import { SettingsPage } from "@/pages/settings";
import { MessageStreamPage } from "@/pages/message-stream";
import { MemoryPage } from "@/pages/memory";
import { IntentsPage } from "@/pages/intents";
import {
  archiveTask, awaitingTaskWorkspace, fitWorkColumns, isMissingOperation, isUnstartedTask, markSeen, subscribeWorkActivity,
  taskConversationsGet, taskTitle, WORK_LEFT_COLUMN, WORK_RIGHT_COLUMN, workColumnDragMax, workManagerSub,
  workProjectSub, workSelection, workStatusLabel, workStorage, workSubFromHash, workTaskSub, workViewSub,
  type WorkEmbeddedViewPage,
} from "@/lib/work";
import { getTaskManagerProfile, type TaskManagerProfileView } from "@/lib/task-manager-profile";
import { isGateShown } from "@/lib/gates";
import { useFullScreen } from "@/lib/full-screen";
import { useProjects } from "@/lib/use-projects";
import { formatUsd } from "@/lib/usage";
import { cn } from "@/lib/utils";
import { WorkConversationStateProvider, useWorkConversationStore, workConversationKey } from "@/lib/use-work-conversation-state";

const LINK = "text-xs text-primary underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const ICON_BTN = "flex h-7 w-7 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-lg text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-45";
const ICON_BTN_ACTIVE = "bg-accent text-foreground";
const MARK_SEEN_GAP_MS = 5000;
const ENDED_TASK = new Set(["completed", "failed", "cancelled", "stopped"]);
const EMBEDDED_VIEW_LABELS: Record<WorkEmbeddedViewPage, string> = {
  tasks: "任务",
  ledger: "账本",
  schedules: "定时任务",
  gates: "审批关卡",
  history: "执行历史",
  settings: "系统设置",
  dashboard: "概览",
  messages: "消息流",
  memory: "记忆",
  intents: "意图",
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
  return (
    <button
      type="button"
      onClick={onToggle}
      // Keep textarea focus and active IME composition undisturbed when toggled with a pointer.
      onMouseDown={(event) => event.preventDefault()}
      aria-label={full ? "退出全屏" : "全屏显示对话"}
      title={full ? "退出全屏 (Esc)" : "全屏显示对话"}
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
  const conversations = useWorkConversationStore();
  const { projects } = useProjects();
  const projectMentions = (projects ?? []).map((p) => ({
    id: `project:${p.project_id}`,
    label: p.name,
    insertText: `@${p.name}`,
    description: p.work_dir || "项目",
  }));
  const [detail, setDetail] = useState<{ id: string; task?: TaskDetail; error?: string; missing?: boolean }>({ id: "" });
  const [retry, setRetry] = useState(0);
  const [switcher, setSwitcher] = useState(false);
  const [quickSquadOpen, setQuickSquadOpen] = useState(false);
  const [brainstormOpen, setBrainstormOpen] = useState(false);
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
  const [draftActionError, setDraftActionError] = useState<string | null>(null);
  const [managerRoster, setManagerRoster] = useState<ManagerRosterItem[]>([]);
  const [activeSessions, setActiveSessions] = useState<UnifiedManagerSession[]>([]);
  const [creatingSession, setCreatingSession] = useState(false);
  const [restoringSession, setRestoringSession] = useState(false);
  const [taskAgents, setTaskAgents] = useState<ChatTargetInfo[]>([]);
  const [taskCenterTab, setTaskCenterTab] = useState<"conversation" | WorkSplitInspectorTab>("conversation");
  const [splitOpen, setSplitOpen] = useState(false);
  const [splitTab, setSplitTab] = useState<WorkSplitInspectorTab>("files");
  const [diffFocusPath, setDiffFocusPath] = useState<string | null>(null);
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
  const rememberSeen = useCallback((id: string, seq: number) => {
    const previous = seen.current.startsWith(`${id}:`) ? Number(seen.current.slice(id.length + 1)) : -1;
    if (!(seq > previous)) return;
    seen.current = `${id}:${seq}`;
    markSeen(id, seq).catch((err: unknown) => console.error(err));
  }, []);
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
    setDraftActionError(null);
    setTaskCenterTab("conversation");
    const persisted = readWorkSplitState(taskId);
    setSplitOpen(persisted.open);
    setSplitTab(persisted.tab);
    setDiffFocusPath(null);
    setTerminalOpen(false);
  }, [taskId]);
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
        ? "此状态没有对话卡片，无法定位" : "关卡已更新，请刷新");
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
    if (task.task_id !== id) throw new Error("任务详情与当前任务不匹配，请刷新");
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
    return startPolling(async signal => {
      const revision = takeDetailEpoch(detailEpoch.current, taskId);
      try {
        const task = await fetchTaskDetail(taskId, signal);
        if (signal.aborted || detailEpochOf(detailEpoch.current, taskId) !== revision) return;
        if (task.task_id !== taskId) throw new Error("任务详情与当前任务不匹配，请刷新");
        conversations.cache(cacheKey, { task });
        setDetail(current => (
          current.id === taskId && detailEpochOf(detailEpoch.current, taskId) === revision ? { id: taskId, task } : current
        ));
        return !isActiveTask(task);
      } catch (err) {
        if (!signal.aborted && detailEpochOf(detailEpoch.current, taskId) === revision)
          setDetail(current => current.id === taskId ? { ...current, error: errorText(err) } : current);
      }
    }, 2000);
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
      if (task.task_id !== taskId) throw new Error("任务详情与当前任务不匹配，请刷新");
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

  const openTask = useCallback((id: string) => {
    onNavigate(`task/${encodeURIComponent(id)}`);
  }, [onNavigate]);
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
    try {
      const ok = await restoreOperatorSession(sid);
      if (ok) bumpSessions();
    } finally {
      setRestoringSession(false);
    }
  }, [restoringSession, bumpSessions]);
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
  const taskTerminalCwd =
    (selected?.task_workspace?.worktree?.state === "active" ? selected.task_workspace.worktree.path : "")
    || selected?.task_workspace?.workspace_dir
    || selected?.work_dir
    || "";
  useEffect(() => {
    if (!hasDesktopTerminal || !taskId || !taskTerminalCwd) {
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
  }, [hasDesktopTerminal, taskId, taskTerminalCwd, selectedTaskAgentId, selected?.status]);

  useEffect(() => {
    if (!hasDesktopTerminal || !taskId || !taskTerminalCwd) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.repeat || !(event.metaKey || event.ctrlKey) || event.altKey || event.key.toLowerCase() !== "j") return;
      event.preventDefault();
      setTerminalOpen((prev) => !prev);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [hasDesktopTerminal, taskId, taskTerminalCwd]);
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

  const toggleAttention = () => {
    setAttentionCollapsed((prev) => {
      const next = !prev;
      workStorage.setAttentionCollapsed(next);
      return next;
    });
  };
  const activeManagerInfo = managerRoster.find((m) => m.id === activeManagerId);
  const activeManagerLabel = activeManagerId === "manager"
    ? digitalEmployeeDisplayName(activeManagerInfo?.name)
    : (activeManagerInfo?.name || activeManagerId);
  const currentSessionMeta = activeSessions.find((s) => s.sessionId === activeManagerSessionId);
  const stepAgents = taskAgents.filter((t) => t.kind === "worker" || t.kind === "reviewer");
  const plannerAgent = taskAgents.find((t) => t.kind === "planner");
  const selectedStepAgent = selectedTaskAgentId ? stepAgents.find((t) => t.id === selectedTaskAgentId) : undefined;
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
  const heading = selected ? taskTitle(selected.title, selected.created_at, selected.task_id) : "";
  const listButton = !isFull ? (
    !listInFlow ? (
      <button
        ref={listOpener}
        type="button"
        aria-haspopup="dialog"
        aria-expanded={listOpen}
        aria-label="打开任务列表"
        title="任务列表"
        onClick={() => openDrawer("list")}
        className={ICON_BTN}
      >
        <PanelLeftOpen className="h-4 w-4" aria-hidden="true" />
      </button>
    ) : leftCollapsed ? (
      <button
        type="button"
        onClick={() => collapseLeft(false)}
        aria-label="展开左栏"
        title="展开左栏 (⌘\)"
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
    if (!view) throw new Error("数字员工模型读取失败");
    const next = profileSnapshotFrom(view);
    if (pageLive.current && selectionRef.current === taskId) {
      setProfileState({ taskId, snapshot: next });
    }
    return next;
  }, [taskId]);

  const appendToTaskComposer = useCallback((snippet: string) => {
    if (!taskId || !snippet.trim()) return;
    const identity = globalMode === "task"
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
      conversation.current?.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息"]')?.focus();
    }, 0);
  }, [taskId, globalMode, conversations, splitOpen, taskCenterTab]);

  const toggleSplitMode = useCallback(() => {
    setSplitOpen((prev) => {
      if (!prev) {
        let nextTab = splitTab;
        if (taskCenterTab === "diff" || taskCenterTab === "files" || taskCenterTab === "preview" || taskCenterTab === "git_pr" || taskCenterTab === "room") {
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
    const stepsSummary = steps.length > 0 ? `${verifiedSteps}/${steps.length}` : "0 步";
    const gates = selected.gates ?? [];
    const openGatesCount = gates.filter((g) => g.state === "open" || g.state === "discussing").length;
    const gatesSummary = openGatesCount > 0 ? `${openGatesCount} 待处理` : `${gates.length} 个`;
    const reqVersions = selected.requirement_versions ?? [];
    const reqVersion = reqVersions.length > 0 ? Math.max(...reqVersions.map((v) => v.version)) : (selected.requirement ? 1 : null);
    const reqSummary = reqVersion !== null ? `v${reqVersion}` : "未填写";
    const modelSummary = profileSnapshot?.effective?.model || profileSnapshot?.effective?.name || null;
    const costSummary = selected.cost && selected.cost.runs > 0 && Number.isFinite(selected.cost.cost_usd)
      ? formatUsd(selected.cost.cost_usd)
      : null;

    return (
      <div className="divide-y divide-border/60">
        <WorkCollapsibleSection
          id="detail-steps"
          title="执行步骤"
          summary={stepsSummary}
          defaultOpen={isActiveTask(selected) || steps.length > 0}
          className="border-b-0"
        >
          <WorkSteps task={selected} onOpenGate={step => openGate(step.step_key)} />
        </WorkCollapsibleSection>

        <WorkCollapsibleSection
          id="detail-gates"
          title="审批关卡"
          summary={gatesSummary}
          defaultOpen={openGatesCount > 0}
          className="border-b-0"
        >
          <WorkGates task={selected} onOpenGate={openGate} />
        </WorkCollapsibleSection>

        {!draftControls && (
          <WorkCollapsibleSection
            id="detail-controls"
            title="控制操作"
            summary={workStatusLabel(selected.status)}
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
          title="需求说明"
          summary={reqSummary}
          defaultOpen={false}
          className="border-b-0"
        >
          <WorkRequirement task={selected} onRefresh={async () => { await refreshDetail(); }} />
        </WorkCollapsibleSection>

        {profileSnapshot && (
          <WorkCollapsibleSection
            id="detail-model"
            title="执行模型"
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
            title="沙盒环境"
            summary="网络白名单"
            defaultOpen={false}
            className="border-b-0"
          >
            <WorkTaskSandbox projectId={selected.project_id ?? null} />
          </WorkCollapsibleSection>
        )}

        <WorkCollapsibleSection
          id="detail-changes"
          title="文件改动"
          summary={isUnstartedTask(selected.status) ? "未开始" : undefined}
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
          title="花费统计"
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
        aria-label="任务列表"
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
        {listOpen && !isFull && <div className="shrink-0 border-b border-border p-3"><Button type="button" variant="outline" onClick={() => closeDrawer("list")}>关闭</Button></div>}
        <div className="min-h-0 flex-1">
        <WorkList
          selection={selection}
          activeManagerSessionId={activeManagerSessionId}
          sessionRefreshToken={sessionRefreshToken}
          taskRefreshToken={taskRefreshToken}
          preferredProjectId={preferredProjectId}
          onOpenTask={openTask}
          onOpenManager={openManager}
          onSelectSession={openManagerSession}
          onOpenProject={openProject}
          onOpenGates={openGatesInWork}
          onCollapseLeft={listInFlow ? () => collapseLeft(true) : undefined}
          onFinder={onFinder}
          onFind={openSwitcher}
        />
        </div>
      </aside>
      {threeColumns && !isFull && !leftCollapsed && <ColumnHandle label="调整左栏宽度" edge="left" value={fitted.leftRem} min={Math.min(WORK_LEFT_COLUMN.min, leftMax)} max={leftMax} onChange={next => commitColumn("left", next)} />}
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
          {selection.kind === "manager" ? (
            <>
              <header aria-label="当前任务" className="flex h-11 shrink-0 items-center gap-1.5 border-b border-border/70 px-3">
                {listButton}
                <div className="flex min-w-0 flex-1 items-center gap-2">
                  <h1 className="truncate text-sm font-semibold text-foreground" title={activeManagerLabel}>{activeManagerLabel}</h1>
                  {currentSessionMeta && (
                    <span className="hidden items-center gap-1.5 truncate rounded-md bg-muted/55 px-2 py-0.5 text-xs text-muted-foreground sm:inline-flex">
                      <span className="truncate max-w-[14rem]">{currentSessionMeta.title}</span>
                      <span className="shrink-0 text-[10px] opacity-75">{channelBadgeLabel(currentSessionMeta.channel)}</span>
                    </span>
                  )}
                  {currentSessionMeta?.state === "archived" && activeManagerId === "manager" && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={restoringSession}
                      onClick={() => void handleRestoreHeaderSession(currentSessionMeta.sessionId)}
                      className="h-6 gap-1 px-2 text-[11px]"
                    >
                      <RotateCcw className="h-3 w-3" aria-hidden="true" />
                      恢复会话
                    </Button>
                  )}
                </div>
                <div className="flex shrink-0 items-center gap-0.5">
                  <button
                    type="button"
                    disabled={creatingSession}
                    onClick={() => void handleCreateHeaderSession()}
                    aria-label="新建会话"
                    title="新建会话 (N)"
                    className={ICON_BTN}
                  >
                    <Plus className="h-4 w-4" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    onClick={() => setQuickSquadOpen(true)}
                    aria-label="快速组队"
                    title="快速组队"
                    className={ICON_BTN}
                  >
                    <Users className="h-4 w-4" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    onClick={() => setBrainstormOpen(true)}
                    aria-label="多模型脑暴圆桌"
                    title="多模型脑暴圆桌"
                    className={ICON_BTN}
                  >
                    <Sparkles className="h-4 w-4" aria-hidden="true" />
                  </button>
                  {!isFull && (
                    <button
                      type="button"
                      onClick={toggleAttention}
                      aria-label={attentionCollapsed ? "展开待关注栏" : "收起待关注栏"}
                      title={attentionCollapsed ? "展开待关注栏" : "收起待关注栏"}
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
              <ManagerWorkConversation
                managerId={activeManagerId}
                sessionId={selection.sessionId}
                mentions={projectMentions}
                onSessionChange={(nextSid) => openManagerSession(activeManagerId, nextSid)}
                onMessageActivity={bumpSessions}
                onForkFromMessage={handleForkManagerMessage}
              />
            </>
          ) : selection.kind === "project" ? (() => {
            const activeProjectName = projects?.find((p) => p.project_id === selection.projectId)?.name ?? selection.projectId;
            return (
              <>
                <header aria-label="当前项目" className="flex h-11 shrink-0 items-center gap-1.5 border-b border-border/70 px-3">
                  {listButton}
                  <nav aria-label="项目路径" className="flex min-w-0 flex-1 items-center gap-1.5 text-sm">
                    <span className="shrink-0 text-xs text-muted-foreground">项目</span>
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
            return (
              <>
                <header aria-label="工作台内嵌视图" className="flex h-11 shrink-0 items-center gap-2 border-b border-border/70 px-3">
                  {listButton}
                  {embeddedTaskId && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      onClick={() => openTask(embeddedTaskId)}
                      className="h-7 shrink-0 px-2 text-xs text-muted-foreground hover:text-foreground"
                    >
                      ← 返回任务对话
                    </Button>
                  )}
                  <span className="min-w-0 flex-1 truncate text-sm font-semibold text-foreground">
                    {EMBEDDED_VIEW_LABELS[selection.page]}
                  </span>
                </header>
                <div data-work-embedded={selection.page} className="min-h-0 flex-1 overflow-y-auto">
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
                  {selection.page === "settings" && (
                    <SettingsPage sub={selection.sub} />
                  )}
                  {selection.page === "dashboard" && (
                    <div className="p-6"><DashboardPage /></div>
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
                </div>
              </>
            );
          })() : !selected ? (
            <div className="flex min-h-0 flex-1 flex-col">
              {listButton && <div className="flex h-11 shrink-0 items-center border-b border-border/70 px-3">{listButton}</div>}
              <div className="min-h-0 flex-1 overflow-y-auto p-4">
                <header aria-label="当前任务" className="space-y-3">
                  {isFull && (
                    <div className="flex justify-end">
                      <WorkFullScreenButton full={isFull} onToggle={handleToggleFull} />
                    </div>
                  )}
                  {detail.id !== taskId || !detail.error ? <p role="status">正在加载任务…</p>
                    : detail.missing ? <PlannerWorkConversation taskId={taskId} missing />
                      : <div role="alert"><p className="[overflow-wrap:anywhere]">{detail.error}</p><Button variant="outline" onClick={() => setRetry(n => n + 1)}>重试</Button></div>}
                </header>
              </div>
            </div>
          ) : (
            <>
              <header aria-label="当前任务" className="shrink-0 space-y-1.5 border-b border-border/70 px-3 py-2">
                <div className="flex min-w-0 items-center gap-1.5">
                  {listButton}
                  <h1 className="min-w-0 flex-1 truncate text-sm font-semibold" title={heading}>{heading}</h1>
                  <TaskStatusMark status={selected.status} label={workStatusLabel(selected.status)} />
                  <div className="flex shrink-0 items-center gap-0.5">
                    {!isFull && (
                      <>
                        <button
                          type="button"
                          onClick={() => setQuickSquadOpen(true)}
                          aria-label="快速组队"
                          title="快速组队"
                          className={ICON_BTN}
                        >
                          <Users className="h-4 w-4" aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          onClick={() => setBrainstormOpen(true)}
                          aria-label="多模型脑暴圆桌"
                          title="多模型脑暴圆桌"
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
                            aria-label="内置终端"
                            title="内置终端 (⌘J)"
                            aria-pressed={terminalOpen}
                            onClick={() => setTerminalOpen((prev) => !prev)}
                            className={cn(ICON_BTN, terminalOpen && ICON_BTN_ACTIVE)}
                          >
                            <Terminal className="h-4 w-4" aria-hidden="true" />
                          </button>
                        )}
                        <button
                          type="button"
                          aria-label={splitOpen ? "关闭双栏分屏" : "双栏分屏检查器"}
                          title={splitOpen ? "关闭双栏分屏" : "双栏分屏检查器"}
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
                        aria-label={rightCollapsed ? "展开任务详情" : "收起任务详情"}
                        title={rightCollapsed ? "展开任务详情" : "收起任务详情"}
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
                        aria-label="展开任务详情"
                        title="任务详情"
                        onClick={() => openDrawer("detail")}
                        className={cn(ICON_BTN, detailOpen && ICON_BTN_ACTIVE)}
                      >
                        <PanelRightOpen className="h-4 w-4" aria-hidden="true" />
                      </button>
                    ))}
                    <WorkFullScreenButton full={isFull} onToggle={handleToggleFull} />
                  </div>
                </div>
                {selected.project_name && <p className="truncate text-xs text-muted-foreground" title={selected.project_name}>{selected.project_name}</p>}
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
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
                      打开任务页面
                    </a>
                    {isUnstartedTask(selected.status) && (
                      <div className="inline-flex flex-wrap items-center gap-1.5">
                        <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] font-medium text-muted-foreground">
                          未启动草稿
                        </span>
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={draftActionBusy !== null || controlBusy}
                          onClick={() => void handleArchiveSelectedDraft()}
                          className="h-6 gap-1 px-2 text-[11px]"
                        >
                          <Archive className="h-3 w-3" aria-hidden="true" />
                          {draftActionBusy === "archive" ? "归档中…" : "归档"}
                        </Button>
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={draftActionBusy !== null || controlBusy}
                          onClick={() => void handleDeleteSelectedDraft()}
                          className="h-6 gap-1 px-2 text-[11px] text-destructive hover:text-destructive"
                        >
                          <Trash2 className="h-3 w-3" aria-hidden="true" />
                          {draftActionBusy === "delete" ? "删除中…" : "删除草稿"}
                        </Button>
                      </div>
                    )}
                  </div>
                  {!isUnstartedTask(selected.status) && !awaitingTaskWorkspace(selected.status) && (
                    <div role="tablist" aria-label="任务工作区视图" className="inline-flex rounded-lg border border-border/70 bg-muted/40 p-0.5">
                      <button
                        type="button"
                        role="tab"
                        aria-selected={!splitOpen && taskCenterTab === "conversation"}
                        onClick={() => selectCenterView("conversation")}
                        className={`rounded-md px-2 py-0.5 text-xs font-medium transition-colors ${!splitOpen && taskCenterTab === "conversation" ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        对话
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={splitOpen ? splitTab === "diff" : taskCenterTab === "diff"}
                        onClick={() => selectCenterView("diff")}
                        className={`rounded-md px-2 py-0.5 text-xs font-medium transition-colors ${(splitOpen ? splitTab === "diff" : taskCenterTab === "diff") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        代码改动
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={splitOpen ? splitTab === "files" : taskCenterTab === "files"}
                        onClick={() => selectCenterView("files")}
                        className={`rounded-md px-2 py-0.5 text-xs font-medium transition-colors ${(splitOpen ? splitTab === "files" : taskCenterTab === "files") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        文件
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={splitOpen ? splitTab === "preview" : taskCenterTab === "preview"}
                        onClick={() => selectCenterView("preview")}
                        className={`rounded-md px-2 py-0.5 text-xs font-medium transition-colors ${(splitOpen ? splitTab === "preview" : taskCenterTab === "preview") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        预览
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={splitOpen ? splitTab === "git_pr" : taskCenterTab === "git_pr"}
                        onClick={() => selectCenterView("git_pr")}
                        className={`rounded-md px-2 py-0.5 text-xs font-medium transition-colors ${(splitOpen ? splitTab === "git_pr" : taskCenterTab === "git_pr") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        Git &amp; PR
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={splitOpen ? splitTab === "room" : taskCenterTab === "room"}
                        onClick={() => selectCenterView("room")}
                        className={`rounded-md px-2 py-0.5 text-xs font-medium transition-colors ${(splitOpen ? splitTab === "room" : taskCenterTab === "room") ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground"}`}
                      >
                        协作室
                      </button>
                    </div>
                  )}
                </div>
                {stepAgents.length > 0 && (splitOpen || taskCenterTab === "conversation") && (
                  <div role="tablist" aria-label="任务智能体会话" className="flex flex-wrap items-center gap-1.5 pt-1">
                    <button
                      type="button"
                      role="tab"
                      aria-selected={!selectedStepAgent}
                      onClick={() => openTaskAgent(taskId)}
                      className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${!selectedStepAgent ? "bg-primary/12 text-primary" : "bg-muted/50 text-muted-foreground hover:bg-accent hover:text-foreground"}`}
                    >
                      规划者会话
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
                          className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${activeTab ? "bg-primary/12 text-primary" : "bg-muted/50 text-muted-foreground hover:bg-accent hover:text-foreground"}`}
                        >
                          {taskAgentShortLabel(agent)}
                        </button>
                      );
                    })}
                  </div>
                )}
                {gateError && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{gateError}</p>}
                {draftActionError && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{draftActionError}</p>}
                {detail.error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">任务刷新失败： {detail.error}</p>}
              </header>
              {draftControls && <WorkControls key={taskId} task={selected} onRefresh={refreshDetail}
                disabled={draftSaving} compact onResult={onControlResult} onDeleted={() => { bumpTasks(); openManager("manager"); }} />}
              <div ref={conversation} data-work-detail="" className="flex min-h-0 min-w-0 flex-1 flex-col">
                <div data-work-now="" className="shrink-0 empty:hidden border-b border-border px-4" />
                {(() => {
                  const conversationPane = selectedStepAgent ? (
                    <WorkAgentTranscript
                      taskId={taskId}
                      agent={selectedStepAgent}
                      canSendToPlanner={Boolean(plannerAgent?.can_send)}
                      onSentToPlanner={() => openTaskAgent(taskId)}
                    />
                  ) : isUnstartedTask(selected.status) ? (
                    <div className="min-h-0 flex-1 overflow-y-auto">
                      <WorkDraft key={taskId} task={selected} onRefresh={refreshDetail} disabled={controlBusy} onBusy={setDraftSaving} />
                    </div>
                  ) : !globalMode ? (
                    <p role="status" className="p-4">正在检查对话可用性</p>
                  ) : globalMode === "task" ? (
                    <TaskWorkConversation key={taskId} taskId={taskId} detail={selected} task={selected} onGateChanged={onGateChanged} mentions={projectMentions} />
                  ) : (
                    <PlannerWorkConversation key={taskId} taskId={taskId} detail={selected} task={selected} onGateChanged={onGateChanged} />
                  );

                  const renderInspector = (tab: WorkSplitInspectorTab) => {
                    if (tab === "diff") {
                      return (
                        <WorkDiffViewer
                          taskId={taskId}
                          initialPath={diffFocusPath}
                          dispatchMode={globalMode === "task" ? "task" : "planner"}
                          onSentToAgent={() => { if (!splitOpen) setTaskCenterTab("conversation"); }}
                        />
                      );
                    }
                    if (tab === "files") {
                      return <WorkFileExplorer taskId={taskId} onReferencePath={appendToTaskComposer} />;
                    }
                    if (tab === "git_pr") {
                      return (
                        <WorkGitPrPanel
                          taskId={taskId}
                          dispatchMode={globalMode === "task" ? "task" : "planner"}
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
                  if (taskCenterTab === "diff" || taskCenterTab === "files" || taskCenterTab === "preview" || taskCenterTab === "git_pr" || taskCenterTab === "room") {
                    return renderInspector(taskCenterTab);
                  }
                  return conversationPane;
                })()}
              </div>
              {hasDesktopTerminal && taskTerminalCwd && (
                <WorkTerminalDrawer
                  cwd={taskTerminalCwd}
                  open={terminalOpen}
                  onClose={() => setTerminalOpen(false)}
                  resumeCommand={taskResumeCommand || buildCliResumeCommand(profileSnapshot?.effective?.runtime, null)}
                />
              )}
            </>
          )}
        </div>
        {showAttention && <WorkAttention hidden={isFull} />}
      </div>
      {threeColumns && selected && !rightCollapsed && !isFull && (
        <ColumnHandle label="调整右栏宽度" edge="right" value={fitted.rightRem} min={Math.min(WORK_RIGHT_COLUMN.min, rightMax)} max={rightMax} onChange={next => commitColumn("right", next)} />
      )}
      {threeColumns && selected && !rightCollapsed && (
        <aside
          aria-label="任务详情"
          hidden={isFull || undefined}
          inert={isFull || undefined}
          className={isFull ? "hidden" : "flex min-h-0 shrink-0 flex-col overflow-y-auto border-l border-border/70"}
          style={{ width: `${fitted.rightRem}rem` }}
        >
          <div className="flex h-11 shrink-0 items-center justify-between border-b border-border/70 px-3">
            <span className="text-xs font-medium text-muted-foreground">任务详情</span>
            <button
              type="button"
              aria-expanded={true}
              aria-label="收起任务详情"
              title="收起任务详情"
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
        <aside ref={panelRef} aria-label="任务详情" role="dialog" aria-modal="true"
          onKeyDown={event => trapTab(event, panelRef.current)}
          className={`fixed inset-y-0 right-0 flex min-h-0 flex-col overflow-y-auto border-l border-border bg-background ${listInFlow ? "w-[min(24rem,calc(100vw-3rem))]" : "w-[min(20rem,calc(100vw-3rem))]"}`}
          style={{ zIndex: drawerZ("detail") }}>
          <div className="shrink-0 border-b border-border p-3"><Button type="button" variant="outline" onClick={() => closeDrawer("detail")}>关闭任务详情</Button></div>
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
    </div>
  );
}
