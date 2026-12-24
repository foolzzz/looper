import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { Archive, Bot, ChevronDown, ChevronRight, Folder, FolderOpen, Loader2, PanelLeftClose, Plus, RotateCcw, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { formatEmployeeDisplayName } from "@/components/digital-employee-roster-pane";
import { LABEL } from "@/components/registry-ui";
import { ProjectDialog } from "@/components/project-dialog";
import { SandboxExemptBadge } from "@/components/sandbox-exempt-badge";
import { deleteTask, fetchTasks, isActiveTask, isTaskGroup, stopTask, type Project, type TaskInfo } from "@/lib/api";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
import {
  botSessionHref,
  fetchBotSessionTree,
  listBotSessions,
  type BotSessionItem,
} from "@/lib/api-sessions";
import type { WorkerSpecialist } from "@/lib/specialists-api";
import { useWorkLocale, type Locale } from "@/lib/i18n";
import { waitForTaskInactive } from "@/lib/task-stop-wait";
import { errorText } from "@/lib/use-action";
import { useProjects } from "@/lib/use-projects";
import { useWorkConversationStore } from "@/lib/use-work-conversation-state";
import { HOVER_PREFETCH_DELAY_MS, NEIGHBOR_PREFETCH_DELAY_MS, prefetchWorkTask } from "@/lib/work-prefetch";
import { isPlainClick, WorkTaskLink } from "@/components/work-row";
import { WorkAgentSessions } from "@/components/work-agent-sessions";
import { fromServerWorkerNodes, WorkSessionTree, type SessionWorkerTreeItem } from "@/components/work-session-tree";
import {
  TaskAgentsToggleButton,
  TaskAgentsTree,
  type ActiveTaskAgentsSnapshot,
} from "@/components/work-task-agents";
import { WorkUserGates } from "@/components/work-user-gates";
import { WorkCollapsibleSection } from "@/components/work-collapsible-section";
import {
  archiveTask,
  fetchArchivedTasks,
  isArchivableTaskStatus,
  needsYouHeading,
  operationExists,
  taskTitle,
  unarchiveTask,
  unavailableCopy,
  useWorkSection,
  waitingHeading,
  waitingTotal,
  workAttention,
  workProjectSub,
  workStatusLabel,
  workStorage,
  type WorkSelection,
  type WorkTask,
} from "@/lib/work";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const FILTER = `h-8 w-full pointer-coarse:h-11 rounded-md border border-input bg-transparent px-2 text-xs text-foreground ${FOCUS}`;
const HEADER_ICON_BTN = `flex h-6 w-6 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45 ${FOCUS}`;
const BG_RECENT_3_DAYS_KEY = "looper.work.bgRecent3Days";
const BG_RECENT_DAYS = 3;
const WORK_LENS_KEY = "looper.work.lens";

export type WorkListLens = "bots" | "projects";

function readWorkLens(): WorkListLens {
  try {
    return window.localStorage.getItem(WORK_LENS_KEY) === "projects" ? "projects" : "bots";
  } catch {
    return "bots";
  }
}

function writeWorkLens(lens: WorkListLens): void {
  try {
    window.localStorage.setItem(WORK_LENS_KEY, lens);
  } catch {
    // Private mode / disabled storage keeps in-memory state working.
  }
}

function readBgRecent3Days(): boolean {
  try {
    return window.localStorage.getItem(BG_RECENT_3_DAYS_KEY) !== "false";
  } catch {
    return true;
  }
}

function writeBgRecent3Days(checked: boolean): void {
  try {
    window.localStorage.setItem(BG_RECENT_3_DAYS_KEY, checked ? "true" : "false");
  } catch {
    // Private mode / disabled storage keeps in-memory state working.
  }
}

const STATUS_OPTIONS: { value: string; zh: string; en: string }[] = [
  { value: "", zh: "全部状态", en: "All statuses" },
  { value: "init", zh: "待开始", en: "Not started" },
  { value: "running", zh: "运行中", en: "Running" },
  { value: "waiting", zh: "等待中", en: "Waiting" },
  { value: "waiting_user", zh: "等你回复", en: "Waiting for your reply" },
  { value: "awaiting_budget", zh: "等你决定花费", en: "Awaiting budget decision" },
  { value: "pending", zh: "排队中", en: "Queued" },
  { value: "completed", zh: "已完成", en: "Completed" },
  { value: "failed", zh: "失败", en: "Failed" },
  { value: "cancelled", zh: "已取消", en: "Cancelled" },
  { value: "stopped", zh: "已停止", en: "Stopped" },
];

export function WorkList({
  selection,
  activeManagerSessionId,
  sessionRefreshToken = 0,
  taskRefreshToken = 0,
  preferredProjectId,
  selectedLiveWorkerDispatchId = null,
  selectedTaskAgentId = undefined,
  selectedTaskManagerId = null,
  activeTaskAgentsSnapshot = null,
  onOpenTask,
  onOpenManager,
  onSelectSession,
  onSelectCoordinator,
  onSelectLiveWorker,
  onSelectStepAgent,
  onOpenSpecialist: _onOpenSpecialist,
  onOpenProject,
  onCreateProjectSession,
  onOpenGates,
  onCollapseLeft,
  onFinder,
  onFind,
}: {
  selection: WorkSelection;
  activeManagerSessionId?: string;
  sessionRefreshToken?: number;
  taskRefreshToken?: number;
  preferredProjectId: string | null;
  selectedLiveWorkerDispatchId?: string | null;
  selectedTaskAgentId?: string;
  selectedTaskManagerId?: string | null;
  activeTaskAgentsSnapshot?: ActiveTaskAgentsSnapshot | null;
  onOpenTask: (taskId: string) => void;
  onOpenManager: (managerId?: string) => void;
  onSelectSession?: (managerId: string, sessionId: string) => void;
  onSelectCoordinator?: (taskId: string) => void;
  onSelectLiveWorker?: (taskId: string, worker: LiveWorkerSummary) => void;
  onSelectStepAgent?: (taskId: string, agentId: string) => void;
  onOpenSpecialist?: (specialist: WorkerSpecialist) => void;
  onOpenProject?: (projectId: string) => void;
  onCreateProjectSession?: (projectId: string) => void | Promise<void>;
  onOpenGates?: () => void;
  onCollapseLeft?: () => void;
  onFinder: (available: boolean) => void;
  onFind: () => void;
}) {
  const { locale, tx } = useWorkLocale();
  const store = useWorkConversationStore();
  const { projects, projectsRoot, error: projectsError } = useProjects();
  const open = useWorkSection<WorkTask>("open", true);
  const [projectFilter, setProjectFilter] = useState(() => workStorage.filters().project);
  const [statusFilter, setStatusFilter] = useState(() => workStorage.filters().status);
  const ended = useWorkSection<WorkTask>("ended", true, projectFilter, statusFilter);
  const [archivedTasks, setArchivedTasks] = useState<WorkTask[]>([]);
  const [archivedRefreshToken, setArchivedRefreshToken] = useState(0);
  const [projectTreeRefreshToken, setProjectTreeRefreshToken] = useState(0);
  const [restoringTaskId, setRestoringTaskId] = useState<string | null>(null);
  const [archiveRestoreError, setArchiveRestoreError] = useState<string | null>(null);
  const [waitingOpen, setWaitingOpen] = useState(false);
  const [unstartedOpen, setUnstartedOpen] = useState(true);
  const [finder, setFinder] = useState<boolean | null>(null);
  const [creatingProject, setCreatingProject] = useState(false);
  const [expandedProjectIds, setExpandedProjectIds] = useState<string[]>(() => workStorage.expandedProjects());
  const [workLens, setWorkLens] = useState<WorkListLens>(() => readWorkLens());
  const [bgRecentOnly, setBgRecentOnly] = useState<boolean>(() => readBgRecent3Days());
  const [projectTreeCounts, setProjectTreeCounts] = useState<Record<string, number>>({});
  const scroller = useRef<HTMLDivElement>(null);
  const newSessionBtnRef = useRef<HTMLButtonElement>(null);
  const botsTabRef = useRef<HTMLButtonElement>(null);
  const projectsTabRef = useRef<HTMLButtonElement>(null);
  const restored = useRef(false);
  const scrollTarget = useRef(workStorage.scroll());
  const lastTaskRefreshRef = useRef(taskRefreshToken);
  const hoverTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const hoverCtrlRef = useRef<AbortController | null>(null);

  const cancelHoverPrefetch = useCallback(() => {
    if (hoverTimerRef.current !== null) {
      clearTimeout(hoverTimerRef.current);
      hoverTimerRef.current = null;
    }
    if (hoverCtrlRef.current) {
      hoverCtrlRef.current.abort();
      hoverCtrlRef.current = null;
    }
  }, []);

  useEffect(() => () => {
    cancelHoverPrefetch();
  }, [cancelHoverPrefetch]);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    fetchArchivedTasks(ctrl.signal).then(
      (rows) => { if (live && !ctrl.signal.aborted) setArchivedTasks(rows); },
      () => { if (live && !ctrl.signal.aborted) setArchivedTasks([]); },
    );
    return () => { live = false; ctrl.abort(); };
  }, [taskRefreshToken, archivedRefreshToken]);

  useEffect(() => {
    if (taskRefreshToken === lastTaskRefreshRef.current) return;
    lastTaskRefreshRef.current = taskRefreshToken;
    open.retry();
    ended.retry();
    setProjectTreeRefreshToken((n) => n + 1);
  }, [taskRefreshToken, open.retry, ended.retry]);

  const selectedProjectId = selection.kind === "project" ? selection.projectId : "";
  const prevSelectedProjectRef = useRef<string>("");
  useEffect(() => {
    if (selectedProjectId && selectedProjectId !== prevSelectedProjectRef.current) {
      setExpandedProjectIds((prev) => {
        if (prev.includes(selectedProjectId)) return prev;
        const next = [...prev, selectedProjectId];
        workStorage.setExpandedProjects(next);
        return next;
      });
    }
    prevSelectedProjectRef.current = selectedProjectId;
  }, [selectedProjectId]);

  const expandedProjects = useMemo(() => new Set(expandedProjectIds), [expandedProjectIds]);

  const expandProject = (projectId: string) => {
    setExpandedProjectIds((prev) => {
      if (prev.includes(projectId)) return prev;
      const next = [...prev, projectId];
      workStorage.setExpandedProjects(next);
      return next;
    });
  };

  const toggleProjectExpanded = (projectId: string) => {
    setExpandedProjectIds((prev) => {
      const next = prev.includes(projectId)
        ? prev.filter((id) => id !== projectId)
        : [...prev, projectId];
      workStorage.setExpandedProjects(next);
      return next;
    });
  };

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    operationExists("/api/v1/tasks/select", ctrl.signal).then(
      (ok) => { if (live) setFinder(ok); },
      () => { if (live) setFinder(null); },
    );
    return () => { live = false; ctrl.abort(); };
  }, []);

  useEffect(() => { onFinder(finder !== false); }, [finder, onFinder]);
  useEffect(() => { workStorage.setFilters(projectFilter, statusFilter); }, [projectFilter, statusFilter]);
  useEffect(() => {
    if (preferredProjectId) workStorage.setLastProject(preferredProjectId);
  }, [preferredProjectId]);

  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el || restored.current || !open.ready || !ended.ready) return;
    const restore = () => {
      // A selected task hides the list on narrow screens. Wait for Back to give it layout.
      if (restored.current || el.clientHeight === 0) return;
      el.scrollTop = scrollTarget.current;
      restored.current = true;
    };
    restore();
    const observer = new ResizeObserver(restore);
    observer.observe(el);
    return () => observer.disconnect();
  }, [open.ready, ended.ready]);

  const saveScroll = () => {
    cancelHoverPrefetch();
    if (scroller.current && scroller.current.clientHeight > 0 && restored.current) workStorage.setScroll(scroller.current.scrollTop);
  };

  // Keyboard shortcut `N` inside Work (outside inputs/dialogs) creates a new Digital Employee session.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.repeat || event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || event.key.toLowerCase() !== "n") return;
      const isEditable = (el: EventTarget | null) =>
        el instanceof HTMLElement && (el.isContentEditable || Boolean(el.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"]')));
      if (isEditable(document.activeElement) || isEditable(event.target)) return;
      if (document.querySelector('[role="dialog"]') || newSessionBtnRef.current?.disabled) return;
      event.preventDefault();
      newSessionBtnRef.current?.click();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const openTask = (task: WorkTask) => {
    saveScroll();
    if (task.project_id) workStorage.setLastProject(task.project_id);
    onOpenTask(task.task_id);
  };

  const openTaskById = (taskId: string) => {
    saveScroll();
    onOpenTask(taskId);
  };

  const selectedTaskId = selection.kind === "task" ? selection.taskId : "";

  const scheduleHoverPrefetch = useCallback((taskId: string) => {
    if (!taskId || taskId === selectedTaskId) return;
    cancelHoverPrefetch();
    hoverTimerRef.current = setTimeout(() => {
      hoverTimerRef.current = null;
      const ctrl = new AbortController();
      hoverCtrlRef.current = ctrl;
      void prefetchWorkTask(store, taskId, ctrl.signal);
    }, HOVER_PREFETCH_DELAY_MS);
  }, [selectedTaskId, cancelHoverPrefetch, store]);

  const prefetchTaskNow = useCallback((taskId: string) => {
    if (!taskId || taskId === selectedTaskId) return;
    cancelHoverPrefetch();
    void prefetchWorkTask(store, taskId);
  }, [selectedTaskId, cancelHoverPrefetch, store]);

  // Background low-priority prefetch of adjacent neighbors 500ms after a task is selected.
  // Never fires during initial mount when no task is selected (e.g. manager view or #gates).
  const orderedTaskIds = useMemo(() => {
    const ids: string[] = [];
    const seen = new Set<string>();
    const append = (list: WorkTask[]) => {
      for (const item of list) {
        if (!seen.has(item.task_id)) {
          seen.add(item.task_id);
          ids.push(item.task_id);
        }
      }
    };
    append(open.items);
    append(ended.items);
    return ids;
  }, [open.items, ended.items]);

  useEffect(() => {
    if (selection.kind !== "task" || !selectedTaskId) return;
    const index = orderedTaskIds.indexOf(selectedTaskId);
    if (index < 0) return;
    const neighbors = [orderedTaskIds[index - 1], orderedTaskIds[index + 1]].filter(
      (id): id is string => Boolean(id && id !== selectedTaskId),
    );
    if (neighbors.length === 0) return;
    const ctrl = new AbortController();
    const timer = setTimeout(() => {
      for (const neighborId of neighbors) {
        void prefetchWorkTask(store, neighborId, ctrl.signal);
      }
    }, NEIGHBOR_PREFETCH_DELAY_MS);
    return () => {
      clearTimeout(timer);
      ctrl.abort();
    };
  }, [selection.kind, selectedTaskId, orderedTaskIds, store]);
  const archivedTaskIds = useMemo(() => new Set(archivedTasks.map((t) => t.task_id)), [archivedTasks]);
  const archivedCountByProject = useMemo(() => {
    const map = new Map<string, number>();
    for (const item of archivedTasks) {
      if (item.project_id) {
        map.set(item.project_id, (map.get(item.project_id) ?? 0) + 1);
      }
    }
    return map;
  }, [archivedTasks]);
  const handleProjectTreeCount = useCallback((projectId: string, recentOnly: boolean, total: number) => {
    const key = `${projectId}:${recentOnly ? "3d" : "all"}`;
    setProjectTreeCounts((prev) => (prev[key] === total ? prev : { ...prev, [key]: total }));
  }, []);

  const handleArchiveTaskById = useCallback(async (taskId: string) => {
    await archiveTask(taskId);
    open.retry();
    ended.retry();
    setArchivedRefreshToken((n) => n + 1);
    setProjectTreeRefreshToken((n) => n + 1);
    if (selectedTaskId === taskId) {
      onOpenManager("manager");
    }
  }, [open.retry, ended.retry, selectedTaskId, onOpenManager]);

  const handleArchiveTask = async (task: WorkTask) => {
    await handleArchiveTaskById(task.task_id);
  };

  const handleUnarchiveTask = async (taskId: string) => {
    if (restoringTaskId) return;
    setRestoringTaskId(taskId);
    setArchiveRestoreError(null);
    try {
      await unarchiveTask(taskId);
      setArchivedTasks((prev) => prev.filter((t) => t.task_id !== taskId));
      open.retry();
      ended.retry();
      setArchivedRefreshToken((n) => n + 1);
      setProjectTreeRefreshToken((n) => n + 1);
    } catch (err) {
      setArchiveRestoreError(errorText(err));
    } finally {
      setRestoringTaskId(null);
    }
  };

  const handleDeleteTask = async (task: WorkTask) => {
    if (isTaskGroup(task.group) && isActiveTask({ group: task.group })) {
      await stopTask(task.task_id);
      const ctrl = new AbortController();
      const stopped = await waitForTaskInactive(task.task_id, ctrl.signal);
      if (!stopped) throw new Error(tx("等待任务停止超时，请稍后重试删除", "Timed out waiting for task to stop; please try deleting again"));
    }
    await deleteTask(task.task_id);
    open.retry();
    ended.retry();
    setArchivedRefreshToken((n) => n + 1);
    setProjectTreeRefreshToken((n) => n + 1);
    if (selectedTaskId === task.task_id) {
      onOpenManager("manager");
    }
  };

  const navigateProject = (projectId: string) => {
    saveScroll();
    workStorage.setLastProject(projectId);
    if (onOpenProject) {
      onOpenProject(projectId);
    } else {
      window.location.hash = `work/${workProjectSub(projectId)}`;
    }
  };

  const selectedInOpen = Boolean(selectedTaskId && open.items.some((task) => task.task_id === selectedTaskId));
  const selectedInEnded = Boolean(selectedTaskId && ended.items.some((task) => task.task_id === selectedTaskId));
  const selectedInArchived = Boolean(selectedTaskId && archivedTasks.some((task) => task.task_id === selectedTaskId));
  const openDefaultExpanded = open.items.length > 0 || Boolean(open.error) || open.missing;

  const selectLens = (next: WorkListLens) => {
    setWorkLens(next);
    writeWorkLens(next);
  };

  const handleLensKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>) => {
    let target: WorkListLens | null = null;
    if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
      target = workLens === "bots" ? "projects" : "bots";
    } else if (event.key === "Home") {
      target = "bots";
    } else if (event.key === "End") {
      target = "projects";
    }
    if (!target) return;
    event.preventDefault();
    selectLens(target);
    (target === "bots" ? botsTabRef : projectsTabRef).current?.focus();
  };

  return (
    <div className="flex h-full min-h-0 flex-col bg-background">
      {onCollapseLeft && (
        <div className="flex h-9 shrink-0 items-center justify-between border-b border-border/60 px-3">
          <span className="text-[11px] font-medium text-muted-foreground">{tx("工作台", "Work")}</span>
          <button
            type="button"
            onClick={onCollapseLeft}
            aria-label={tx("收起左栏", "Collapse left pane")}
            title={tx("收起左栏 (⌘\\)", "Collapse left pane (⌘\\)")}
            className={HEADER_ICON_BTN}
          >
            <PanelLeftClose className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}
      <div
        role="tablist"
        aria-label={tx("工作台视角切换", "Workspace lens")}
        data-work-lens-switcher=""
        className="flex shrink-0 items-center gap-1 border-b border-border/60 px-2.5 py-1.5"
      >
        <button
          ref={botsTabRef}
          id="work-lens-tab-bots"
          type="button"
          role="tab"
          aria-selected={workLens === "bots"}
          aria-controls="work-lens-panel-bots"
          tabIndex={workLens === "bots" ? 0 : -1}
          data-work-lens="bots"
          onClick={() => selectLens("bots")}
          onKeyDown={handleLensKeyDown}
          className={cn(
            "inline-flex flex-1 items-center justify-center gap-1.5 rounded-md px-2 py-1 text-[11px] font-medium transition-colors pointer-coarse:min-h-11",
            FOCUS,
            workLens === "bots"
              ? "bg-muted text-foreground shadow-xs"
              : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
          )}
        >
          <Bot className="h-3 w-3 shrink-0" aria-hidden="true" />
          <span>{tx("Bots", "Bots")}</span>
        </button>
        <button
          ref={projectsTabRef}
          id="work-lens-tab-projects"
          type="button"
          role="tab"
          aria-selected={workLens === "projects"}
          aria-controls="work-lens-panel-projects"
          tabIndex={workLens === "projects" ? 0 : -1}
          data-work-lens="projects"
          onClick={() => selectLens("projects")}
          onKeyDown={handleLensKeyDown}
          className={cn(
            "inline-flex flex-1 items-center justify-center gap-1.5 rounded-md px-2 py-1 text-[11px] font-medium transition-colors pointer-coarse:min-h-11",
            FOCUS,
            workLens === "projects"
              ? "bg-muted text-foreground shadow-xs"
              : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
          )}
        >
          <Folder className="h-3 w-3 shrink-0" aria-hidden="true" />
          <span>{tx("项目", "Projects")}</span>
        </button>
      </div>
      <div ref={scroller} aria-label={tx("工作台任务", "Work tasks")} onScroll={saveScroll} className="relative min-h-0 flex-1 overflow-y-auto overscroll-contain py-1">
        {workLens === "projects" ? (
          <div
            id="work-lens-panel-projects"
            role="tabpanel"
            aria-labelledby="work-lens-tab-projects"
          >
            <WorkUserGates
              selection={selection}
              onOpenTask={openTaskById}
              onOpenGates={onOpenGates}
            />
            <div data-projects-lens-panel="" className="pb-2">
              <div className="flex items-center justify-between gap-2 px-3 pt-2 pb-1">
                <span className="text-[10px] font-semibold tracking-wider text-muted-foreground/65">
                  {tx("按项目查看跨 Bot 会话", "Cross-Bot Sessions by Project")}
                </span>
                <button
                  type="button"
                  onClick={() => setCreatingProject(true)}
                  aria-label={tx("新建项目", "New project")}
                  title={tx("新建项目", "New project")}
                  className={HEADER_ICON_BTN}
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              </div>
              {projects === null ? (
                projectsError && <p role="alert" className="px-3 py-1 text-xs text-destructive">{projectsError}</p>
              ) : projects.length === 0 ? (
                <p className="px-3 py-1 text-xs text-muted-foreground">{tx("暂无项目", "No projects")}</p>
              ) : (
                <div className="space-y-0.5 px-2">
                  {projects.map((p) => {
                    const expanded = expandedProjects.has(p.project_id);
                    const isCurrentProject = selectedProjectId === p.project_id;
                    const href = `#work/${workProjectSub(p.project_id)}`;
                    return (
                      <div key={p.project_id} data-projects-lens-item={p.project_id}>
                        <div className="flex items-center gap-0.5">
                          <button
                            type="button"
                            onClick={() => toggleProjectExpanded(p.project_id)}
                            aria-label={expanded ? tx("收起项目会话", "Collapse project sessions") : tx("展开项目会话", "Expand project sessions")}
                            aria-expanded={expanded}
                            className={cn(
                              "flex h-6 w-5 shrink-0 pointer-coarse:h-11 pointer-coarse:w-8 items-center justify-center rounded-md text-muted-foreground/80 transition-colors hover:bg-accent/75 hover:text-foreground",
                              FOCUS,
                            )}
                          >
                            {expanded
                              ? <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
                              : <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />}
                          </button>
                          <a
                            href={href}
                            aria-current={isCurrentProject ? "page" : undefined}
                            onClick={(event) => {
                              if (!isPlainClick(event)) return;
                              event.preventDefault();
                              expandProject(p.project_id);
                              navigateProject(p.project_id);
                            }}
                            className={cn(
                              "flex min-w-0 flex-1 items-center gap-1.5 rounded-lg px-1.5 py-1.5 pointer-coarse:min-h-11 text-[12.5px] leading-[1.35] transition-colors",
                              isCurrentProject
                                ? "bg-muted/85 font-medium text-foreground"
                                : "text-foreground/85 hover:bg-accent/75 hover:text-foreground",
                              FOCUS,
                            )}
                          >
                            {expanded || isCurrentProject
                              ? <FolderOpen className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
                              : <Folder className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />}
                            <span className="min-w-0 flex-1 truncate text-left font-medium">{p.name}</span>
                          </a>
                          {onCreateProjectSession && (
                            <button
                              type="button"
                              onClick={() => void onCreateProjectSession(p.project_id)}
                              aria-label={tx(`在 ${p.name} 新建会话`, `New session in ${p.name}`)}
                              title={tx("在此项目新建会话", "New session in this project")}
                              className={HEADER_ICON_BTN}
                            >
                              <Plus className="h-3 w-3" aria-hidden="true" />
                            </button>
                          )}
                        </div>
                        {expanded && (
                          <ProjectCrossBotSessionsList
                            project={p}
                            selectedTaskId={selectedTaskId}
                            activeManagerSessionId={activeManagerSessionId}
                            selectedLiveWorkerDispatchId={selectedLiveWorkerDispatchId}
                            refreshToken={sessionRefreshToken + projectTreeRefreshToken}
                            onOpenTask={(tid) => {
                              saveScroll();
                              workStorage.setLastProject(p.project_id);
                              onOpenTask(tid);
                            }}
                            onSelectSession={(bid, sid) => {
                              saveScroll();
                              workStorage.setLastProject(p.project_id);
                              if (onSelectSession) onSelectSession(bid, sid);
                              else onOpenManager(bid);
                            }}
                            onSelectTaskWorker={(tid, node) => {
                              saveScroll();
                              workStorage.setLastProject(p.project_id);
                              if (node.rawWorker && onSelectLiveWorker) {
                                onSelectLiveWorker(tid, node.rawWorker);
                              } else if (onSelectStepAgent) {
                                onSelectStepAgent(tid, `live-${node.dispatch_id}`);
                              } else {
                                onOpenTask(tid);
                              }
                            }}
                          />
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
        ) : (
          <div
            id="work-lens-panel-bots"
            role="tabpanel"
            aria-labelledby="work-lens-tab-bots"
          >
            <div className="px-3 pt-2 pb-0.5 text-[10px] font-semibold tracking-wider text-muted-foreground/65">{tx("前台协同", "Collaboration")}</div>
            <WorkAgentSessions
              selection={selection}
              activeManagerSessionId={activeManagerSessionId}
              preferredProjectId={selectedProjectId || preferredProjectId}
              refreshToken={sessionRefreshToken}
              finderAvailable={finder !== false}
              newSessionButtonRef={newSessionBtnRef}
              selectedLiveWorkerDispatchId={selectedLiveWorkerDispatchId}
              selectedTaskManagerId={selectedTaskManagerId}
              onFind={onFind}
              onOpenManager={onOpenManager}
              onOpenTask={openTaskById}
              onSelectSession={onSelectSession}
              onSelectLiveWorker={onSelectLiveWorker}
              onBeforeNavigate={saveScroll}
            />

            <WorkUserGates
              selection={selection}
              onOpenTask={openTaskById}
              onOpenGates={onOpenGates}
            />

            <div className="mt-1 flex items-center justify-between gap-2 border-t border-border/60 px-3 pt-2 pb-0.5">
              <span className="text-[10px] font-semibold tracking-wider text-muted-foreground/65">
                {tx("后台执行", "Background")}
              </span>
              <label className="inline-flex cursor-pointer select-none items-center gap-1.5 rounded px-1 py-0.5 text-[11px] font-medium text-muted-foreground transition-colors hover:text-foreground pointer-coarse:min-h-11 pointer-coarse:px-2">
                <input
                  type="checkbox"
                  data-bg-recent-3d=""
                  checked={bgRecentOnly}
                  onChange={(event) => {
                    const next = event.target.checked;
                    setBgRecentOnly(next);
                    writeBgRecent3Days(next);
                  }}
                  className={cn("h-3 w-3 cursor-pointer rounded border-border accent-primary", FOCUS)}
                />
                <span>{tx("仅近 3 天", "Last 3 days")}</span>
              </label>
            </div>
            <WorkCollapsibleSection
              id="projects"
              title={tx("项目", "Projects")}
              count={projects && projects.length > 0 ? projects.length : undefined}
              defaultOpen={true}
              forceOpen={selection.kind === "project"}
              bodyClassName="px-2 pb-2"
              actions={
                <button
                  type="button"
                  onClick={() => setCreatingProject(true)}
                  aria-label={tx("新建项目", "New project")}
                  title={tx("新建项目", "New project")}
                  className={HEADER_ICON_BTN}
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              }
            >
          {projects === null ? (
            projectsError && <p className="px-2 py-1 text-xs text-destructive">{projectsError}</p>
          ) : projects.length === 0 ? (
            <p className="px-2 py-1 text-xs text-muted-foreground">{tx("暂无项目", "No projects")}</p>
          ) : (
            <div className="space-y-0.5">
              {projects.map((p) => {
                const expanded = expandedProjects.has(p.project_id);
                const isCurrentProject = selectedProjectId === p.project_id;
                const href = `#work/${workProjectSub(p.project_id)}`;
                const archivedForProject = archivedCountByProject.get(p.project_id) ?? 0;
                const unarchivedTaskCount = Math.max(0, p.task_count - archivedForProject);
                const treeCountKey = `${p.project_id}:${bgRecentOnly ? "3d" : "all"}`;
                const displayTaskCount = expanded && treeCountKey in projectTreeCounts
                  ? projectTreeCounts[treeCountKey]
                  : unarchivedTaskCount;
                return (
                  <div key={p.project_id} data-project-tree-item={p.project_id}>
                    <div className="flex items-center gap-0.5">
                      <button
                        type="button"
                        onClick={() => toggleProjectExpanded(p.project_id)}
                        aria-label={expanded ? tx("收起项目任务", "Collapse project tasks") : tx("展开项目任务", "Expand project tasks")}
                        aria-expanded={expanded}
                        title={expanded ? tx("收起项目任务", "Collapse project tasks") : tx("展开项目任务", "Expand project tasks")}
                        className={cn(
                          "flex h-6 w-5 shrink-0 pointer-coarse:h-11 pointer-coarse:w-8 items-center justify-center rounded-md text-muted-foreground/80 transition-colors hover:bg-accent/75 hover:text-foreground",
                          FOCUS,
                        )}
                      >
                        {expanded
                          ? <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
                          : <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />}
                      </button>
                      <a
                        href={href}
                        aria-current={isCurrentProject ? "page" : undefined}
                        onClick={(event) => {
                          if (!isPlainClick(event)) return;
                          event.preventDefault();
                          if (isCurrentProject) {
                            toggleProjectExpanded(p.project_id);
                          } else {
                            expandProject(p.project_id);
                          }
                          navigateProject(p.project_id);
                        }}
                        title={`${p.name}${p.work_dir ? ` — ${p.work_dir}` : ""}\n${tx(
                          `${displayTaskCount} 个任务，${p.active_count} 个进行中`,
                          `${displayTaskCount} ${displayTaskCount === 1 ? "task" : "tasks"}, ${p.active_count} active`,
                        )}`}
                        className={cn(
                          "flex min-w-0 flex-1 items-center gap-1.5 rounded-lg px-1.5 py-1.5 pointer-coarse:min-h-11 text-[12.5px] leading-[1.35] transition-colors",
                          isCurrentProject
                            ? "bg-muted/85 font-medium text-foreground"
                            : "text-foreground/85 hover:bg-accent/75 hover:text-foreground",
                          FOCUS,
                        )}
                      >
                        {expanded || isCurrentProject
                          ? <FolderOpen className={cn("h-3.5 w-3.5 shrink-0", isCurrentProject ? "text-foreground" : "text-muted-foreground")} aria-hidden="true" />
                          : <Folder className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />}
                        <span className="min-w-0 flex-1 truncate text-left font-medium">{p.name}</span>
                        <SandboxExemptBadge project={p} className="shrink-0" />
                        {p.active_count > 0 ? (
                          <span className="flex shrink-0 items-center gap-1 text-[11px] tabular-nums text-primary">
                            <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                            {p.active_count}
                            <span className="sr-only">{tx(" 个进行中", " active")}</span>
                          </span>
                        ) : (
                          <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground">
                            {displayTaskCount}
                            <span className="sr-only">{tx(" 个任务", displayTaskCount === 1 ? " task" : " tasks")}</span>
                          </span>
                        )}
                      </a>
                    </div>
                    {expanded && (
                      <ProjectTaskTree
                        project={p}
                        selectedTaskId={selectedTaskId}
                        selectedLiveWorkerDispatchId={selectedLiveWorkerDispatchId}
                        selectedTaskAgentId={selectedTaskAgentId}
                        activeTaskAgentsSnapshot={activeTaskAgentsSnapshot}
                        archivedTaskIds={archivedTaskIds}
                        recentOnly={bgRecentOnly}
                        refreshToken={projectTreeRefreshToken}
                        onCountChange={handleProjectTreeCount}
                        onOpenTask={(taskId) => {
                          saveScroll();
                          workStorage.setLastProject(p.project_id);
                          onOpenTask(taskId);
                        }}
                        onSelectCoordinator={(taskId) => {
                          saveScroll();
                          workStorage.setLastProject(p.project_id);
                          if (onSelectCoordinator) onSelectCoordinator(taskId);
                          else onOpenTask(taskId);
                        }}
                        onSelectLiveWorker={onSelectLiveWorker ? (taskId, worker) => {
                          saveScroll();
                          workStorage.setLastProject(p.project_id);
                          onSelectLiveWorker(taskId, worker);
                        } : undefined}
                        onSelectStepAgent={onSelectStepAgent ? (taskId, agentId) => {
                          saveScroll();
                          workStorage.setLastProject(p.project_id);
                          onSelectStepAgent(taskId, agentId);
                        } : undefined}
                        onArchiveTask={handleArchiveTaskById}
                        onHoverPrefetchStart={scheduleHoverPrefetch}
                        onHoverPrefetchEnd={cancelHoverPrefetch}
                        onPrefetchNow={prefetchTaskNow}
                      />
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </WorkCollapsibleSection>

        <WorkCollapsibleSection
          id="active"
          title={tx("后台任务", "Background tasks")}
          ariaLabel={tx("进行中任务", "Active tasks")}
          ariaBusy={open.loading}
          count={open.items.length > 0 ? open.items.length : undefined}
          defaultOpen={openDefaultExpanded}
          forceOpen={selectedInOpen}
          bodyClassName="pb-1.5"
        >
          <SectionState section="open" state={open} empty={tx("暂无进行中任务", "No active tasks")} locale={locale} tx={tx} />
          <AttentionGroups
            tasks={open.items}
            paging={Boolean(open.next)}
            counts={open.counts}
            needsYouTotal={open.needsYouTotal}
            selection={selection}
            selectedLiveWorkerDispatchId={selectedLiveWorkerDispatchId}
            selectedTaskAgentId={selectedTaskAgentId}
            activeTaskAgentsSnapshot={activeTaskAgentsSnapshot}
            waitingOpen={waitingOpen}
            unstartedOpen={unstartedOpen}
            locale={locale}
            tx={tx}
            onToggleWaiting={() => setWaitingOpen((openNow) => !openNow)}
            onToggleUnstarted={() => setUnstartedOpen((openNow) => !openNow)}
            onOpenTask={openTask}
            onSelectCoordinator={(tid) => {
              saveScroll();
              const matched = open.items.find((item) => item.task_id === tid);
              if (matched?.project_id) workStorage.setLastProject(matched.project_id);
              if (onSelectCoordinator) onSelectCoordinator(tid);
              else onOpenTask(tid);
            }}
            onSelectLiveWorker={onSelectLiveWorker ? (tid, worker) => {
              saveScroll();
              const matched = open.items.find((item) => item.task_id === tid);
              if (matched?.project_id) workStorage.setLastProject(matched.project_id);
              onSelectLiveWorker(tid, worker);
            } : undefined}
            onSelectStepAgent={onSelectStepAgent ? (tid, agentId) => {
              saveScroll();
              const matched = open.items.find((item) => item.task_id === tid);
              if (matched?.project_id) workStorage.setLastProject(matched.project_id);
              onSelectStepAgent(tid, agentId);
            } : undefined}
            onArchiveTask={handleArchiveTask}
            onDeleteTask={handleDeleteTask}
            onHoverPrefetchStart={scheduleHoverPrefetch}
            onHoverPrefetchEnd={cancelHoverPrefetch}
            onPrefetchNow={prefetchTaskNow}
          />
          {open.next && <More loading={open.loading} onClick={open.loadMore} label={tx("加载更多", "Load more")} />}
        </WorkCollapsibleSection>

        <WorkCollapsibleSection
          id="ended"
          title={tx("最近完成", "Recently completed")}
          ariaLabel={tx("最近完成", "Recently completed")}
          ariaBusy={ended.loading}
          count={ended.items.length > 0 ? ended.items.length : undefined}
          defaultOpen={false}
          forceOpen={selectedInEnded}
          bodyClassName="pb-2"
        >
          <div className="grid grid-cols-2 gap-2 px-3 pb-2 pt-1">
            <label className={LABEL}>{tx("项目", "Project")}
              <select aria-label={tx("最近完成任务的项目", "Project filter for completed tasks")} className={FILTER} value={projectFilter} onChange={(event) => setProjectFilter(event.target.value)}>
                <option value="">{tx("全部项目", "All projects")}</option>
                {(projects ?? []).map((project) => <option key={project.project_id} value={project.project_id}>{project.name}</option>)}
              </select>
            </label>
            <label className={LABEL}>{tx("状态", "Status")}
              <select aria-label={tx("最近完成任务的状态", "Status filter for completed tasks")} className={FILTER} value={statusFilter} onChange={(event) => setStatusFilter(event.target.value)}>
                {STATUS_OPTIONS.map((opt) => <option key={opt.value || "all"} value={opt.value}>{tx(opt.zh, opt.en)}</option>)}
              </select>
            </label>
          </div>
          <SectionState section="ended" state={ended} empty={tx("暂无最近完成的任务", "No recently completed tasks")} locale={locale} tx={tx} />
          {ended.items.map((task) => (
            <div
              key={task.task_id}
              className="contents"
              onMouseEnter={() => scheduleHoverPrefetch(task.task_id)}
              onMouseLeave={cancelHoverPrefetch}
              onPointerDown={() => prefetchTaskNow(task.task_id)}
            >
              <WorkTaskLink
                task={task}
                current={selection.kind === "task" && selection.taskId === task.task_id}
                selectedLiveWorkerDispatchId={selectedLiveWorkerDispatchId}
                selectedTaskAgentId={selectedTaskAgentId}
                activeTaskAgentsSnapshot={activeTaskAgentsSnapshot}
                onActivate={() => openTask(task)}
                onSelectCoordinator={(tid) => {
                  saveScroll();
                  if (task.project_id) workStorage.setLastProject(task.project_id);
                  if (onSelectCoordinator) onSelectCoordinator(tid);
                  else onOpenTask(tid);
                }}
                onSelectLiveWorker={onSelectLiveWorker ? (tid, worker) => {
                  saveScroll();
                  if (task.project_id) workStorage.setLastProject(task.project_id);
                  onSelectLiveWorker(tid, worker);
                } : undefined}
                onSelectStepAgent={onSelectStepAgent ? (tid, agentId) => {
                  saveScroll();
                  if (task.project_id) workStorage.setLastProject(task.project_id);
                  onSelectStepAgent(tid, agentId);
                } : undefined}
                onArchive={handleArchiveTask}
                onDelete={handleDeleteTask}
              />
            </div>
          ))}
          {ended.next && <More loading={ended.loading} onClick={ended.loadMore} label={tx("加载更多", "Load more")} />}
        </WorkCollapsibleSection>

        {archivedTasks.length > 0 && (
          <WorkCollapsibleSection
            id="archived"
            title={tx(`已归档任务 (${archivedTasks.length})`, `Archived tasks (${archivedTasks.length})`)}
            ariaLabel={tx("已归档任务", "Archived tasks")}
            defaultOpen={false}
            forceOpen={selectedInArchived}
            bodyClassName="px-1.5 pb-2"
          >
            {archiveRestoreError && (
              <p role="alert" className="px-2 pb-1 text-[11px] text-destructive [overflow-wrap:anywhere]">{archiveRestoreError}</p>
            )}
            <div className="space-y-0.5">
              {archivedTasks.map((task) => {
                const title = taskTitle(task.title, task.created_at, task.task_id, locale);
                const current = selectedTaskId === task.task_id;
                const restoring = restoringTaskId === task.task_id;
                return (
                  <div key={task.task_id} className="group flex items-center gap-1">
                    <a
                      href={`#work/task/${encodeURIComponent(task.task_id)}`}
                      aria-current={current ? "page" : undefined}
                      title={title}
                      onMouseEnter={() => scheduleHoverPrefetch(task.task_id)}
                      onMouseLeave={cancelHoverPrefetch}
                      onPointerDown={() => prefetchTaskNow(task.task_id)}
                      onClick={(event) => {
                        if (!isPlainClick(event)) return;
                        event.preventDefault();
                        openTask(task);
                      }}
                      className={cn(
                        "flex min-w-0 flex-1 flex-col gap-0.5 rounded-lg px-2 py-1.5 text-left transition-colors pointer-coarse:min-h-11",
                        current
                          ? "bg-muted/85 font-medium text-foreground"
                          : "text-muted-foreground hover:bg-accent/70 hover:text-foreground",
                        FOCUS,
                      )}
                    >
                      <span className="truncate text-[12px] leading-[1.35] font-medium">{title}</span>
                      <span className="truncate text-[11px] leading-tight text-muted-foreground/85">
                        {workStatusLabel(task.status, locale)}
                        {task.project_name ? ` · ${task.project_name}` : ""}
                      </span>
                    </a>
                    <button
                      type="button"
                      disabled={restoringTaskId !== null}
                      onClick={() => void handleUnarchiveTask(task.task_id)}
                      aria-label={tx(`恢复任务 ${title}`, `Restore task ${title}`)}
                      title={tx("恢复任务", "Restore task")}
                      className={cn(
                        "inline-flex h-6 shrink-0 items-center gap-1 rounded-md border border-border/70 px-1.5 text-[11px] font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45",
                        FOCUS,
                      )}
                    >
                      {restoring
                        ? <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                        : <RotateCcw className="h-3 w-3" aria-hidden="true" />}
                      <span>{tx("恢复", "Restore")}</span>
                    </button>
                  </div>
                );
              })}
            </div>
          </WorkCollapsibleSection>
        )}
          </div>
        )}
      </div>

      {creatingProject && createPortal(
        <ProjectDialog
          projectsRoot={projectsRoot}
          onClose={() => setCreatingProject(false)}
          onCreated={(project) => {
            setCreatingProject(false);
            expandProject(project.project_id);
            navigateProject(project.project_id);
          }}
        />,
        document.body,
      )}
    </div>
  );
}

function AttentionGroups({
  tasks,
  paging,
  counts,
  needsYouTotal,
  selection,
  selectedLiveWorkerDispatchId = null,
  selectedTaskAgentId = undefined,
  activeTaskAgentsSnapshot = null,
  waitingOpen,
  unstartedOpen,
  locale,
  tx,
  onToggleWaiting,
  onToggleUnstarted,
  onOpenTask,
  onSelectCoordinator,
  onSelectLiveWorker,
  onSelectStepAgent,
  onArchiveTask,
  onDeleteTask,
  onHoverPrefetchStart,
  onHoverPrefetchEnd,
  onPrefetchNow,
}: {
  tasks: WorkTask[];
  paging: boolean;
  counts: Record<string, number> | null;
  needsYouTotal: number | null;
  selection: WorkSelection;
  selectedLiveWorkerDispatchId?: string | null;
  selectedTaskAgentId?: string;
  activeTaskAgentsSnapshot?: ActiveTaskAgentsSnapshot | null;
  waitingOpen: boolean;
  unstartedOpen: boolean;
  locale: Locale;
  tx: (zh: string, en: string) => string;
  onToggleWaiting: () => void;
  onToggleUnstarted: () => void;
  onOpenTask: (task: WorkTask) => void;
  onSelectCoordinator?: (taskId: string) => void;
  onSelectLiveWorker?: (taskId: string, worker: LiveWorkerSummary) => void;
  onSelectStepAgent?: (taskId: string, agentId: string) => void;
  onArchiveTask: (task: WorkTask) => Promise<void>;
  onDeleteTask: (task: WorkTask) => Promise<void>;
  onHoverPrefetchStart: (taskId: string) => void;
  onHoverPrefetchEnd: () => void;
  onPrefetchNow: (taskId: string) => void;
}) {
  const needsYou = tasks.filter((task) => workAttention(task) === "needs_you");
  const active = tasks.filter((task) => workAttention(task) === "active");
  const unstarted = tasks.filter((task) => workAttention(task) === "unstarted");
  const waiting = tasks.filter((task) => workAttention(task) === "waiting");
  const selectedId = selection.kind === "task" ? selection.taskId : "";
  const selectedInWaiting = waiting.some((task) => task.task_id === selectedId);
  const selectedInUnstarted = unstarted.some((task) => task.task_id === selectedId);
  const waitingExpanded = waitingOpen || selectedInWaiting;
  const unstartedExpanded = unstartedOpen || selectedInUnstarted;
  const total = waitingTotal(counts);
  const showWaiting = waiting.length > 0 || (total !== null && total > 0);
  const showNeedsYou = needsYou.length > 0 || (typeof needsYouTotal === "number" && needsYouTotal > 0);
  const current = (task: WorkTask) => task.task_id === selectedId;
  const renderTaskRow = (task: WorkTask) => (
    <div
      key={task.task_id}
      className="contents"
      onMouseEnter={() => onHoverPrefetchStart(task.task_id)}
      onMouseLeave={onHoverPrefetchEnd}
      onPointerDown={() => onPrefetchNow(task.task_id)}
    >
      <WorkTaskLink
        task={task}
        current={current(task)}
        selectedLiveWorkerDispatchId={selectedLiveWorkerDispatchId}
        selectedTaskAgentId={selectedTaskAgentId}
        activeTaskAgentsSnapshot={activeTaskAgentsSnapshot}
        onActivate={() => onOpenTask(task)}
        onSelectCoordinator={onSelectCoordinator}
        onSelectLiveWorker={onSelectLiveWorker}
        onSelectStepAgent={onSelectStepAgent}
        onArchive={onArchiveTask}
        onDelete={onDeleteTask}
      />
    </div>
  );
  return (
    <>
      {showNeedsYou && (
        <div data-work-group="needs_you">
          <h2 className="px-3 pt-1.5 text-[11px] font-medium text-muted-foreground">{needsYouHeading(needsYouTotal, needsYou.length, paging, locale)}</h2>
          {needsYou.map(renderTaskRow)}
        </div>
      )}
      {active.length > 0 && (
        <div data-work-group="active">
          {showNeedsYou && (
            <h2 className="px-3 pt-1.5 text-[11px] font-medium text-muted-foreground">{tx("进行中", "In progress")}</h2>
          )}
          {active.map(renderTaskRow)}
        </div>
      )}
      {unstarted.length > 0 && (
        <div data-work-group="unstarted">
          <button
            type="button"
            aria-expanded={unstartedExpanded}
            onClick={() => { if (!selectedInUnstarted) onToggleUnstarted(); }}
            className={`flex w-full items-center gap-1 px-3 py-1.5 text-left text-[11px] font-medium text-muted-foreground hover:text-foreground pointer-coarse:min-h-11 ${FOCUS}`}
          >
            {unstartedExpanded
              ? <ChevronDown className="h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />
              : <ChevronRight className="h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />}
            <span>{tx(`未启动草稿 · ${unstarted.length}`, `Unstarted drafts · ${unstarted.length}`)}</span>
          </button>
          {unstartedExpanded && unstarted.map(renderTaskRow)}
        </div>
      )}
      {showWaiting && (
        <div data-work-group="waiting">
          <button
            type="button"
            aria-expanded={waitingExpanded}
            onClick={() => { if (!selectedInWaiting) onToggleWaiting(); }}
            className={`flex w-full items-center gap-1 px-3 py-1.5 text-left text-[11px] font-medium text-muted-foreground hover:text-foreground pointer-coarse:min-h-11 ${FOCUS}`}
          >
            {waitingExpanded
              ? <ChevronDown className="h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />
              : <ChevronRight className="h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />}
            <span>{waitingHeading(total, waiting.length, paging, locale)}</span>
          </button>
          {waitingExpanded && waiting.map(renderTaskRow)}
        </div>
      )}
    </>
  );
}

function SectionState<T>({
  section,
  state,
  empty,
  locale,
  tx,
}: {
  section: "open" | "ended" | "schedules";
  state: { items: T[]; error: string | null; missing: boolean; loading: boolean; retry: () => void };
  empty: string;
  locale: Locale;
  tx: (zh: string, en: string) => string;
}) {
  if (state.missing) return <p role="status" className="px-3 py-1.5 text-xs text-muted-foreground">{unavailableCopy(section, locale)}</p>;
  if (state.error) {
    return (
      <div role="alert" className="space-y-1.5 px-3 py-1.5">
        <p className="text-xs text-destructive">{state.error}</p>
        <Button type="button" variant="outline" size="sm" onClick={state.retry}>{tx("重试", "Retry")}</Button>
      </div>
    );
  }
  if (state.loading && state.items.length === 0) return <p className="px-3 py-1.5 text-xs text-muted-foreground">{tx("正在加载…", "Loading…")}</p>;
  if (state.items.length === 0) return <p className="px-3 py-1.5 text-xs text-muted-foreground">{empty}</p>;
  return null;
}

function More({ loading, onClick, label }: { loading: boolean; onClick: () => void; label: string }) {
  return (
    <div className="px-3 py-1.5">
      <Button type="button" variant="outline" size="sm" disabled={loading} onClick={onClick}>{label}</Button>
    </div>
  );
}

const TREE_ANOMALOUS_STATUSES = new Set([
  "failed", "stopped", "error", "blocked", "stuck", "timed_out", "interrupted", "gate_failed",
]);
const TREE_RUNNING_STATUSES = new Set([
  "running", "executing", "planning", "verifying", "assigned", "stopping", "handing_back", "gating",
]);
const TREE_WAITING_STATUSES = new Set([
  "waiting_user", "awaiting_budget", "waiting", "pending", "init", "draft", "queued", "paused",
]);
const TREE_NEEDS_YOU_STATUSES = new Set(["waiting_user", "awaiting_budget"]);
const TREE_DESTRUCTIVE_STATUSES = new Set(["failed", "error", "blocked", "stuck", "timed_out", "gate_failed"]);

export function projectTaskSortBucket(task: Pick<TaskInfo, "status" | "group">): number {
  const group = String(task.group || "");
  if (TREE_ANOMALOUS_STATUSES.has(task.status) || group === "attention") return 0;
  if (TREE_RUNNING_STATUSES.has(task.status)) return 1;
  if (TREE_WAITING_STATUSES.has(task.status) || group === "needs_you" || group === "ready" || group === "draft") return 2;
  if (isActiveTask(task as TaskInfo)) return 1;
  return 3;
}

function projectTaskTimestampMs(task: Pick<TaskInfo, "updated_at" | "created_at">): number {
  const raw = task.updated_at || task.created_at || "";
  const parsed = raw ? Date.parse(raw) : Number.NaN;
  return Number.isFinite(parsed) ? parsed : 0;
}

export function sortProjectTreeTasks(tasks: TaskInfo[]): TaskInfo[] {
  return [...tasks].sort((a, b) => {
    const bucketDiff = projectTaskSortBucket(a) - projectTaskSortBucket(b);
    if (bucketDiff !== 0) return bucketDiff;
    const timeDiff = projectTaskTimestampMs(b) - projectTaskTimestampMs(a);
    if (timeDiff !== 0) return timeDiff;
    const rawDiff = (b.updated_at || b.created_at || "").localeCompare(a.updated_at || a.created_at || "");
    if (rawDiff !== 0) return rawDiff;
    return b.task_id.localeCompare(a.task_id);
  });
}

function ProjectTaskStatusIndicator({ status }: { status: string }) {
  if (TREE_RUNNING_STATUSES.has(status) && status !== "stopping" && status !== "handing_back") {
    return <Loader2 className="h-3 w-3 shrink-0 motion-safe:animate-spin text-primary" aria-hidden="true" />;
  }
  const color = TREE_DESTRUCTIVE_STATUSES.has(status)
    ? "bg-destructive"
    : TREE_NEEDS_YOU_STATUSES.has(status) || status === "pending" || status === "stopped" || status === "interrupted" || status === "stopping" || status === "handing_back"
      ? "bg-warning"
      : status === "completed" || status === "done" || status === "succeeded"
        ? "bg-success"
        : "bg-muted-foreground/70";
  return <span aria-hidden="true" className={cn("h-1.5 w-1.5 shrink-0 rounded-full", color)} />;
}

function ProjectTaskTree({
  project,
  selectedTaskId,
  selectedLiveWorkerDispatchId = null,
  selectedTaskAgentId = undefined,
  activeTaskAgentsSnapshot = null,
  archivedTaskIds,
  recentOnly,
  refreshToken,
  onCountChange,
  onOpenTask,
  onSelectCoordinator,
  onSelectLiveWorker,
  onSelectStepAgent,
  onArchiveTask,
  onHoverPrefetchStart,
  onHoverPrefetchEnd,
  onPrefetchNow,
}: {
  project: Project;
  selectedTaskId: string;
  selectedLiveWorkerDispatchId?: string | null;
  selectedTaskAgentId?: string;
  activeTaskAgentsSnapshot?: ActiveTaskAgentsSnapshot | null;
  archivedTaskIds: Set<string>;
  recentOnly: boolean;
  refreshToken: number;
  onCountChange?: (projectId: string, recentOnly: boolean, total: number) => void;
  onOpenTask: (taskId: string) => void;
  onSelectCoordinator?: (taskId: string) => void;
  onSelectLiveWorker?: (taskId: string, worker: LiveWorkerSummary) => void;
  onSelectStepAgent?: (taskId: string, agentId: string) => void;
  onArchiveTask: (taskId: string) => Promise<void>;
  onHoverPrefetchStart: (taskId: string) => void;
  onHoverPrefetchEnd: () => void;
  onPrefetchNow: (taskId: string) => void;
}) {
  const { tx } = useWorkLocale();
  const [items, setItems] = useState<TaskInfo[]>([]);
  const [nextBefore, setNextBefore] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [archivingTaskId, setArchivingTaskId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const [expandedTaskIds, setExpandedTaskIds] = useState<Record<string, boolean>>({});
  const seqRef = useRef(0);

  useEffect(() => {
    const token = ++seqRef.current;
    let alive = true;
    setLoading(true);
    setError(null);
    setNextBefore(null);
    fetchTasks({
      projectId: project.project_id,
      limit: 50,
      excludeScheduled: false,
      sort: "priority",
      ...(recentOnly ? { sinceDays: BG_RECENT_DAYS } : {}),
    })
      .then((page) => {
        if (!alive || seqRef.current !== token) return;
        const rows = page.tasks ?? [];
        setItems(rows);
        setNextBefore(page.next_before ?? null);
        const countValues = page.counts
          ? Object.values(page.counts).filter((n) => typeof n === "number" && Number.isFinite(n))
          : [];
        if (countValues.length > 0) {
          onCountChange?.(project.project_id, recentOnly, countValues.reduce((sum, n) => sum + n, 0));
        } else if (rows.length === 0 && !page.next_before) {
          onCountChange?.(project.project_id, recentOnly, 0);
        }
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (!alive || seqRef.current !== token) return;
        setError(errorText(err));
        setLoading(false);
      });
    return () => { alive = false; };
  }, [project.project_id, project.task_count, project.active_count, recentOnly, reloadToken, refreshToken, onCountChange]);

  const loadMore = () => {
    if (!nextBefore || loadingMore) return;
    const token = ++seqRef.current;
    setLoadingMore(true);
    setError(null);
    fetchTasks({
      projectId: project.project_id,
      limit: 50,
      before: nextBefore,
      excludeScheduled: false,
      sort: "priority",
      ...(recentOnly ? { sinceDays: BG_RECENT_DAYS } : {}),
    })
      .then((page) => {
        if (seqRef.current !== token) return;
        setItems((prev) => {
          const seen = new Set(prev.map((item) => item.task_id));
          const merged = [...prev];
          for (const task of page.tasks ?? []) {
            if (!seen.has(task.task_id)) {
              seen.add(task.task_id);
              merged.push(task);
            }
          }
          return merged;
        });
        setNextBefore(page.next_before ?? null);
        setLoadingMore(false);
      })
      .catch((err: unknown) => {
        if (seqRef.current !== token) return;
        setError(errorText(err));
        setLoadingMore(false);
      });
  };

  const handleArchive = async (taskId: string) => {
    if (archivingTaskId) return;
    setArchivingTaskId(taskId);
    setError(null);
    try {
      await onArchiveTask(taskId);
      setItems((prev) => prev.filter((item) => item.task_id !== taskId));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setArchivingTaskId(null);
    }
  };

  const visibleItems = useMemo(
    () => items.filter((item) => !archivedTaskIds.has(item.task_id)),
    [items, archivedTaskIds],
  );
  const sorted = useMemo(() => sortProjectTreeTasks(visibleItems), [visibleItems]);
  const hasMore = Boolean(nextBefore);

  return (
    <div
      role="group"
      aria-label={tx(`${project.name} 的任务`, `Tasks in ${project.name}`)}
      className="ml-3.5 mt-0.5 space-y-0.5 border-l border-border/60 pl-2"
    >
      {loading && items.length === 0 ? (
        <p className="px-2 py-1 text-[11px] text-muted-foreground">{tx("正在加载任务…", "Loading tasks…")}</p>
      ) : error && items.length === 0 ? (
        <div role="alert" className="flex items-center gap-2 px-2 py-1 text-[11px] text-destructive">
          <span className="min-w-0 flex-1 truncate">{error}</span>
          <button
            type="button"
            onClick={() => setReloadToken((n) => n + 1)}
            className={cn("shrink-0 text-foreground underline", FOCUS)}
          >
            {tx("重试", "Retry")}
          </button>
        </div>
      ) : sorted.length === 0 ? (
        <p className="px-2 py-1 text-[11px] text-muted-foreground">
          {recentOnly ? tx("近 3 天暂无任务", "No tasks in the last 3 days") : tx("暂无任务", "No tasks")}
        </p>
      ) : (
        <>
          {sorted.map((task) => {
            const title = task.name || task.requirement || task.task_id;
            const current = selectedTaskId === task.task_id;
            const canArchive = isArchivableTaskStatus(task.status);
            const archiving = archivingTaskId === task.task_id;
            const agentsExpanded = Boolean(expandedTaskIds[task.task_id]);
            return (
              <div key={task.task_id} data-project-task-item={task.task_id}>
                <div className="group flex items-center gap-0.5">
                  <TaskAgentsToggleButton
                    taskId={task.task_id}
                    taskLabel={title}
                    expanded={agentsExpanded}
                    onToggle={() =>
                      setExpandedTaskIds((prev) => ({ ...prev, [task.task_id]: !prev[task.task_id] }))
                    }
                  />
                  <a
                    href={`#work/task/${encodeURIComponent(task.task_id)}`}
                    aria-current={current ? "page" : undefined}
                    title={title}
                    onMouseEnter={() => onHoverPrefetchStart(task.task_id)}
                    onMouseLeave={onHoverPrefetchEnd}
                    onPointerDown={() => onPrefetchNow(task.task_id)}
                    onClick={(event) => {
                      if (!isPlainClick(event)) return;
                      event.preventDefault();
                      onOpenTask(task.task_id);
                    }}
                    className={cn(
                      "flex min-w-0 flex-1 items-center gap-1.5 rounded-md px-1.5 py-1 pointer-coarse:min-h-10 text-[12px] leading-[1.35] transition-colors",
                      current
                        ? "bg-muted/85 font-medium text-foreground"
                        : "text-foreground/80 hover:bg-accent/70 hover:text-foreground",
                      FOCUS,
                    )}
                  >
                    <ProjectTaskStatusIndicator status={task.status} />
                    <span className="min-w-0 flex-1 truncate">{title}</span>
                  </a>
                  {canArchive && (
                    <button
                      type="button"
                      disabled={archivingTaskId !== null}
                      onClick={() => void handleArchive(task.task_id)}
                      aria-label={tx(`归档任务 ${title}`, `Archive task ${title}`)}
                      title={tx("归档任务", "Archive task")}
                      className={cn(
                        HEADER_ICON_BTN,
                        "transition-opacity",
                        archiving ? "opacity-100" : "opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 pointer-coarse:opacity-100",
                      )}
                    >
                      {archiving
                        ? <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                        : <Archive className="h-3 w-3" aria-hidden="true" />}
                    </button>
                  )}
                </div>
                {agentsExpanded && (
                  <TaskAgentsTree
                    taskId={task.task_id}
                    expanded={agentsExpanded}
                    taskStatusHint={task.status}
                    coordinatorModeHint={task.coordinator_mode}
                    isCurrentTask={current}
                    selectedLiveWorkerDispatchId={selectedLiveWorkerDispatchId}
                    selectedTaskAgentId={selectedTaskAgentId}
                    activeSnapshot={activeTaskAgentsSnapshot}
                    onSelectCoordinator={onSelectCoordinator ?? onOpenTask}
                    onSelectLiveWorker={onSelectLiveWorker}
                    onSelectStepAgent={onSelectStepAgent}
                  />
                )}
              </div>
            );
          })}
          {error && (
            <p role="alert" className="px-2 py-0.5 text-[11px] text-destructive">{error}</p>
          )}
          {hasMore && (
            <button
              type="button"
              disabled={loadingMore}
              onClick={loadMore}
              className={cn(
                "w-full rounded-md px-2 py-1 text-left text-[11px] font-medium text-muted-foreground transition-colors hover:bg-accent/60 hover:text-foreground disabled:opacity-50",
                FOCUS,
              )}
            >
              {loadingMore ? tx("加载中…", "Loading…") : tx("加载更多", "Load more")}
            </button>
          )}
        </>
      )}
    </div>
  );
}

function ProjectCrossBotSessionsList({
  project,
  selectedTaskId,
  activeManagerSessionId,
  selectedLiveWorkerDispatchId,
  refreshToken,
  onOpenTask,
  onSelectSession,
  onSelectTaskWorker,
}: {
  project: Project;
  selectedTaskId: string;
  activeManagerSessionId?: string;
  selectedLiveWorkerDispatchId?: string | null;
  refreshToken: number;
  onOpenTask: (taskId: string) => void;
  onSelectSession: (botId: string, sessionId: string) => void;
  onSelectTaskWorker?: (taskId: string, node: SessionWorkerTreeItem) => void;
}) {
  const { locale, tx } = useWorkLocale();
  const [items, setItems] = useState<BotSessionItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [unsupported, setUnsupported] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [treeError, setTreeError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const [expandedTrees, setExpandedTrees] = useState<Record<string, SessionWorkerTreeItem[]>>({});
  const [loadingTreeKey, setLoadingTreeKey] = useState<string | null>(null);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    setLoading(true);
    setError(null);
    listBotSessions(
      { project_id: project.project_id, include_worker_projects: true, lifecycle_state: "active", limit: 30 },
      ctrl.signal,
    )
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        if (res.unsupported) {
          setUnsupported(true);
          setItems([]);
        } else {
          setUnsupported(false);
          setItems(res.items);
        }
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        setUnsupported(false);
        setError(errorText(err));
      })
      .finally(() => {
        if (live && !ctrl.signal.aborted) setLoading(false);
      });
    return () => {
      live = false;
      ctrl.abort();
    };
  }, [project.project_id, refreshToken, reloadToken]);

  const toggleWorkersTree = async (sess: BotSessionItem) => {
    const k = `${sess.bot_id}:${sess.session_key}`;
    if (k in expandedTrees) {
      setExpandedTrees((prev) => {
        const next = { ...prev };
        delete next[k];
        return next;
      });
      return;
    }
    setLoadingTreeKey(k);
    setTreeError(null);
    try {
      const tree = await fetchBotSessionTree(sess.bot_id, sess.session_key);
      setExpandedTrees((prev) => ({
        ...prev,
        [k]: tree ? fromServerWorkerNodes(tree.root.children) : [],
      }));
    } catch (err) {
      setTreeError(errorText(err));
    } finally {
      setLoadingTreeKey((cur) => (cur === k ? null : cur));
    }
  };

  if (loading) {
    return (
      <div className="ml-5 flex items-center gap-1.5 py-1 text-[11px] text-muted-foreground">
        <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
        <span>{tx("加载跨 Bot 会话…", "Loading cross-Bot sessions…")}</span>
      </div>
    );
  }
  if (error) {
    return (
      <div
        role="alert"
        data-project-cross-bot-error={project.project_id}
        className="ml-4 mt-0.5 flex items-center justify-between gap-1.5 rounded border border-destructive/30 bg-destructive/5 px-2 py-1 text-[11px] text-destructive"
      >
        <span className="min-w-0 truncate" title={error}>{error}</span>
        <div className="flex shrink-0 items-center gap-1">
          <button
            type="button"
            onClick={() => setReloadToken((n) => n + 1)}
            className={cn("inline-flex items-center rounded px-1 py-0.5 font-medium underline-offset-2 hover:underline pointer-coarse:min-h-11 pointer-coarse:px-2", FOCUS)}
          >
            {tx("重试", "Retry")}
          </button>
          <button
            type="button"
            aria-label={tx("关闭错误", "Dismiss error")}
            onClick={() => setError(null)}
            className={cn("inline-flex items-center justify-center rounded p-0.5 hover:bg-accent pointer-coarse:min-h-11 pointer-coarse:min-w-11", FOCUS)}
          >
            <X className="h-3 w-3" aria-hidden="true" />
          </button>
        </div>
      </div>
    );
  }
  if (unsupported || items.length === 0) {
    return (
      <p className="ml-5 py-1 text-[11px] text-muted-foreground">
        {tx("暂无活跃的跨 Bot 会话", "No active cross-Bot sessions")}
      </p>
    );
  }

  return (
    <div data-project-cross-bot-sessions={project.project_id} className="ml-4 mt-0.5 space-y-0.5 border-l border-border/60 pl-2">
      {treeError && (
        <div
          role="alert"
          className="flex items-center justify-between gap-1 rounded px-1.5 py-1 text-[11px] text-destructive"
        >
          <span className="min-w-0 truncate" title={treeError}>{treeError}</span>
          <button
            type="button"
            aria-label={tx("关闭错误", "Dismiss error")}
            onClick={() => setTreeError(null)}
            className={cn("inline-flex shrink-0 items-center justify-center rounded p-0.5 hover:bg-accent pointer-coarse:min-h-11 pointer-coarse:min-w-11", FOCUS)}
          >
            <X className="h-3 w-3" aria-hidden="true" />
          </button>
        </div>
      )}
      {items.map((sess) => {
        const k = `${sess.bot_id}:${sess.session_key}`;
        const botLabel = formatEmployeeDisplayName({ id: sess.bot_id, name: sess.bot_name }, locale);
        const isCurrent = Boolean(
          (sess.legacy_task_id && sess.legacy_task_id === selectedTaskId)
          || (!sess.legacy_task_id && sess.chat_session_id === activeManagerSessionId),
        );
        const hasWorkers = sess.total_worker_count > 0;
        const treeNodes = expandedTrees[k];
        const treeOpen = k in expandedTrees;

        return (
          <div key={k} className="space-y-0.5">
            <div className="flex min-w-0 items-center gap-0.5">
              {hasWorkers ? (
                <button
                  type="button"
                  aria-expanded={treeOpen}
                  aria-label={
                    treeOpen
                      ? tx("收起子 Worker 会话", "Collapse worker sessions")
                      : tx("展开子 Worker 会话", "Expand worker sessions")
                  }
                  onClick={() => void toggleWorkersTree(sess)}
                  className={cn(
                    "flex h-5 w-4 shrink-0 pointer-coarse:h-11 pointer-coarse:w-8 items-center justify-center rounded text-muted-foreground/80 hover:bg-accent hover:text-foreground",
                    FOCUS,
                  )}
                >
                  {loadingTreeKey === k ? (
                    <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                  ) : treeOpen ? (
                    <ChevronDown className="h-3 w-3" aria-hidden="true" />
                  ) : (
                    <ChevronRight className="h-3 w-3" aria-hidden="true" />
                  )}
                </button>
              ) : (
                <span className="h-5 w-1.5 shrink-0" aria-hidden="true" />
              )}
              <a
                href={botSessionHref(sess)}
                aria-current={isCurrent ? "page" : undefined}
                onClick={(event) => {
                  if (!isPlainClick(event)) return;
                  event.preventDefault();
                  if (sess.legacy_task_id) onOpenTask(sess.legacy_task_id);
                  else onSelectSession(sess.bot_id, sess.chat_session_id);
                }}
                className={cn(
                  "flex min-w-0 flex-1 items-center gap-1.5 rounded-md px-1.5 py-1 text-[11.5px] transition-colors pointer-coarse:min-h-11",
                  FOCUS,
                  isCurrent
                    ? "bg-muted/85 font-medium text-foreground"
                    : "text-foreground/85 hover:bg-accent/70 hover:text-foreground",
                )}
              >
                {sess.runtime_state === "working" ? (
                  <Loader2
                    aria-hidden="true"
                    data-session-working-spinner=""
                    className="h-3 w-3 shrink-0 motion-safe:animate-spin text-primary"
                  />
                ) : (
                  <span
                    className={cn(
                      "h-1.5 w-1.5 shrink-0 rounded-full",
                      sess.runtime_state === "needs_you"
                        ? "bg-warning"
                        : "bg-muted-foreground/55",
                    )}
                    aria-hidden="true"
                  />
                )}
                <span className="min-w-0 flex-1 truncate">{sess.title}</span>
                <span className="shrink-0 rounded bg-muted/75 px-1 py-0 text-[10px] text-muted-foreground">
                  {botLabel}
                </span>
                {sess.match_kind === "worker" && (
                  <span className="shrink-0 rounded bg-primary/10 px-1 py-0 text-[10px] text-primary">
                    {tx("跨仓", "Cross")}
                  </span>
                )}
              </a>
            </div>
            {treeOpen && treeNodes && treeNodes.length > 0 && (
              <div className="ml-3 border-l border-border/60 pl-1.5">
                <WorkSessionTree
                  nodes={treeNodes}
                  taskId={sess.legacy_task_id}
                  botId={sess.bot_id}
                  chatSessionId={sess.chat_session_id}
                  rootProjectId={sess.project_id}
                  isCurrentTask={isCurrent}
                  selectedDispatchId={selectedLiveWorkerDispatchId ?? null}
                  onSelectWorker={(node) => {
                    if (sess.legacy_task_id) {
                      if (onSelectTaskWorker) onSelectTaskWorker(sess.legacy_task_id, node);
                      else onOpenTask(sess.legacy_task_id);
                    } else {
                      onSelectSession(sess.bot_id, sess.chat_session_id);
                    }
                  }}
                />
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
