import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChevronDown, ChevronRight, Folder, FolderOpen, Loader2, PanelLeftClose, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { LABEL } from "@/components/registry-ui";
import { ProjectDialog } from "@/components/project-dialog";
import { SandboxExemptBadge } from "@/components/sandbox-exempt-badge";
import { deleteTask, fetchTasks, isActiveTask, isTaskGroup, stopTask, type Project, type TaskInfo } from "@/lib/api";
import { waitForTaskInactive } from "@/lib/task-stop-wait";
import { errorText } from "@/lib/use-action";
import { useProjects } from "@/lib/use-projects";
import { isPlainClick, WorkTaskLink } from "@/components/work-row";
import { WorkAgentSessions } from "@/components/work-agent-sessions";
import { WorkUserGates } from "@/components/work-user-gates";
import { WorkCollapsibleSection } from "@/components/work-collapsible-section";
import {
  archiveTask,
  needsYouHeading,
  operationExists,
  unavailableCopy,
  useWorkSection,
  waitingHeading,
  waitingTotal,
  workAttention,
  workProjectSub,
  workStorage,
  type WorkSelection,
  type WorkTask,
} from "@/lib/work";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const FILTER = `h-8 w-full pointer-coarse:h-11 rounded-md border border-input bg-transparent px-2 text-xs text-foreground ${FOCUS}`;
const HEADER_ICON_BTN = `flex h-6 w-6 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45 ${FOCUS}`;

const STATUSES: [string, string][] = [
  ["", "全部状态"],
  ["init", "待开始"],
  ["running", "运行中"],
  ["waiting", "等待中"],
  ["waiting_user", "等你回复"],
  ["awaiting_budget", "等你决定花费"],
  ["pending", "排队中"],
  ["completed", "已完成"],
  ["failed", "失败"],
  ["cancelled", "已取消"],
  ["stopped", "已停止"],
];

export function WorkList({
  selection,
  activeManagerSessionId,
  sessionRefreshToken = 0,
  taskRefreshToken = 0,
  preferredProjectId,
  onOpenTask,
  onOpenManager,
  onSelectSession,
  onOpenProject,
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
  onOpenTask: (taskId: string) => void;
  onOpenManager: (managerId?: string) => void;
  onSelectSession?: (managerId: string, sessionId: string) => void;
  onOpenProject?: (projectId: string) => void;
  onOpenGates?: () => void;
  onCollapseLeft?: () => void;
  onFinder: (available: boolean) => void;
  onFind: () => void;
}) {
  const { projects, projectsRoot, error: projectsError } = useProjects();
  const open = useWorkSection<WorkTask>("open", true);
  const [projectFilter, setProjectFilter] = useState(() => workStorage.filters().project);
  const [statusFilter, setStatusFilter] = useState(() => workStorage.filters().status);
  const ended = useWorkSection<WorkTask>("ended", true, projectFilter, statusFilter);
  const [waitingOpen, setWaitingOpen] = useState(false);
  const [unstartedOpen, setUnstartedOpen] = useState(true);
  const [finder, setFinder] = useState<boolean | null>(null);
  const [creatingProject, setCreatingProject] = useState(false);
  const [expandedProjectIds, setExpandedProjectIds] = useState<string[]>(() => workStorage.expandedProjects());
  const scroller = useRef<HTMLDivElement>(null);
  const newSessionBtnRef = useRef<HTMLButtonElement>(null);
  const restored = useRef(false);
  const scrollTarget = useRef(workStorage.scroll());
  const lastTaskRefreshRef = useRef(taskRefreshToken);

  useEffect(() => {
    if (taskRefreshToken === lastTaskRefreshRef.current) return;
    lastTaskRefreshRef.current = taskRefreshToken;
    open.retry();
    ended.retry();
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

  const handleArchiveTask = async (task: WorkTask) => {
    await archiveTask(task.task_id);
    open.retry();
    ended.retry();
    if (selectedTaskId === task.task_id) {
      onOpenManager("manager");
    }
  };

  const handleDeleteTask = async (task: WorkTask) => {
    if (isTaskGroup(task.group) && isActiveTask({ group: task.group })) {
      await stopTask(task.task_id);
      const ctrl = new AbortController();
      const stopped = await waitForTaskInactive(task.task_id, ctrl.signal);
      if (!stopped) throw new Error("等待任务停止超时，请稍后重试删除");
    }
    await deleteTask(task.task_id);
    open.retry();
    ended.retry();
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
  const openDefaultExpanded = open.items.length > 0 || Boolean(open.error) || open.missing;

  return (
    <div className="flex h-full min-h-0 flex-col bg-background">
      {onCollapseLeft && (
        <div className="flex h-9 shrink-0 items-center justify-between border-b border-border/60 px-3">
          <span className="text-[11px] font-medium text-muted-foreground">工作台</span>
          <button
            type="button"
            onClick={onCollapseLeft}
            aria-label="收起左栏"
            title="收起左栏 (⌘\)"
            className={HEADER_ICON_BTN}
          >
            <PanelLeftClose className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}
      <div ref={scroller} aria-label="工作台任务" onScroll={saveScroll} className="min-h-0 flex-1 overflow-y-auto overscroll-contain py-1">
        <div className="px-3 pt-2 pb-0.5 text-[10px] font-semibold tracking-wider text-muted-foreground/65">前台协同</div>
        <WorkAgentSessions
          selection={selection}
          activeManagerSessionId={activeManagerSessionId}
          refreshToken={sessionRefreshToken}
          finderAvailable={finder !== false}
          newSessionButtonRef={newSessionBtnRef}
          onFind={onFind}
          onOpenManager={onOpenManager}
          onSelectSession={onSelectSession}
          onBeforeNavigate={saveScroll}
        />

        <WorkUserGates
          selection={selection}
          onOpenTask={openTaskById}
          onOpenGates={onOpenGates}
        />

        <div className="mt-1 border-t border-border/60 px-3 pt-2 pb-0.5 text-[10px] font-semibold tracking-wider text-muted-foreground/65">后台执行</div>
        <WorkCollapsibleSection
          id="projects"
          title="项目"
          count={projects && projects.length > 0 ? projects.length : undefined}
          defaultOpen={true}
          forceOpen={selection.kind === "project"}
          bodyClassName="px-2 pb-2"
          actions={
            <button
              type="button"
              onClick={() => setCreatingProject(true)}
              aria-label="新建项目"
              title="新建项目"
              className={HEADER_ICON_BTN}
            >
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          }
        >
          {projects === null ? (
            projectsError && <p className="px-2 py-1 text-xs text-destructive">{projectsError}</p>
          ) : projects.length === 0 ? (
            <p className="px-2 py-1 text-xs text-muted-foreground">暂无项目</p>
          ) : (
            <div className="space-y-0.5">
              {projects.map((p) => {
                const expanded = expandedProjects.has(p.project_id);
                const isCurrentProject = selectedProjectId === p.project_id;
                const href = `#work/${workProjectSub(p.project_id)}`;
                return (
                  <div key={p.project_id} data-project-tree-item={p.project_id}>
                    <div className="flex items-center gap-0.5">
                      <button
                        type="button"
                        onClick={() => toggleProjectExpanded(p.project_id)}
                        aria-label={expanded ? "收起项目任务" : "展开项目任务"}
                        aria-expanded={expanded}
                        title={expanded ? "收起项目任务" : "展开项目任务"}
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
                        title={`${p.name}${p.work_dir ? ` — ${p.work_dir}` : ""}\n${p.task_count} ${p.task_count === 1 ? "task" : "tasks"}, ${p.active_count} active`}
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
                            <span className="sr-only"> active</span>
                          </span>
                        ) : (
                          <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground">
                            {p.task_count}
                            <span className="sr-only">{p.task_count === 1 ? " task" : " tasks"}</span>
                          </span>
                        )}
                      </a>
                    </div>
                    {expanded && (
                      <ProjectTaskTree
                        project={p}
                        selectedTaskId={selectedTaskId}
                        onOpenTask={(taskId) => {
                          saveScroll();
                          workStorage.setLastProject(p.project_id);
                          onOpenTask(taskId);
                        }}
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
          title="后台任务"
          ariaLabel="进行中任务"
          ariaBusy={open.loading}
          count={open.items.length > 0 ? open.items.length : undefined}
          defaultOpen={openDefaultExpanded}
          forceOpen={selectedInOpen}
          bodyClassName="pb-1.5"
        >
          <SectionState section="open" state={open} empty="暂无进行中任务" />
          <AttentionGroups
            tasks={open.items}
            paging={Boolean(open.next)}
            counts={open.counts}
            needsYouTotal={open.needsYouTotal}
            selection={selection}
            waitingOpen={waitingOpen}
            unstartedOpen={unstartedOpen}
            onToggleWaiting={() => setWaitingOpen((openNow) => !openNow)}
            onToggleUnstarted={() => setUnstartedOpen((openNow) => !openNow)}
            onOpenTask={openTask}
            onArchiveTask={handleArchiveTask}
            onDeleteTask={handleDeleteTask}
          />
          {open.next && <More loading={open.loading} onClick={open.loadMore} />}
        </WorkCollapsibleSection>

        <WorkCollapsibleSection
          id="ended"
          title="最近完成"
          ariaLabel="最近完成"
          ariaBusy={ended.loading}
          count={ended.items.length > 0 ? ended.items.length : undefined}
          defaultOpen={false}
          forceOpen={selectedInEnded}
          bodyClassName="pb-2"
        >
          <div className="grid grid-cols-2 gap-2 px-3 pb-2 pt-1">
            <label className={LABEL}>项目
              <select aria-label="最近完成任务的项目" className={FILTER} value={projectFilter} onChange={(event) => setProjectFilter(event.target.value)}>
                <option value="">全部项目</option>
                {(projects ?? []).map((project) => <option key={project.project_id} value={project.project_id}>{project.name}</option>)}
              </select>
            </label>
            <label className={LABEL}>状态
              <select aria-label="最近完成任务的状态" className={FILTER} value={statusFilter} onChange={(event) => setStatusFilter(event.target.value)}>
                {STATUSES.map(([value, label]) => <option key={value || "all"} value={value}>{label}</option>)}
              </select>
            </label>
          </div>
          <SectionState section="ended" state={ended} empty="暂无最近完成的任务" />
          {ended.items.map((task) => (
            <WorkTaskLink
              key={task.task_id}
              task={task}
              current={selection.kind === "task" && selection.taskId === task.task_id}
              onActivate={() => openTask(task)}
              onArchive={handleArchiveTask}
              onDelete={handleDeleteTask}
            />
          ))}
          {ended.next && <More loading={ended.loading} onClick={ended.loadMore} />}
        </WorkCollapsibleSection>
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
  waitingOpen,
  unstartedOpen,
  onToggleWaiting,
  onToggleUnstarted,
  onOpenTask,
  onArchiveTask,
  onDeleteTask,
}: {
  tasks: WorkTask[];
  paging: boolean;
  counts: Record<string, number> | null;
  needsYouTotal: number | null;
  selection: WorkSelection;
  waitingOpen: boolean;
  unstartedOpen: boolean;
  onToggleWaiting: () => void;
  onToggleUnstarted: () => void;
  onOpenTask: (task: WorkTask) => void;
  onArchiveTask: (task: WorkTask) => Promise<void>;
  onDeleteTask: (task: WorkTask) => Promise<void>;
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
  return (
    <>
      {showNeedsYou && (
        <div data-work-group="needs_you">
          <h2 className="px-3 pt-1.5 text-[11px] font-medium text-muted-foreground">{needsYouHeading(needsYouTotal, needsYou.length, paging)}</h2>
          {needsYou.map((task) => (
            <WorkTaskLink key={task.task_id} task={task} current={current(task)} onActivate={() => onOpenTask(task)} onArchive={onArchiveTask} onDelete={onDeleteTask} />
          ))}
        </div>
      )}
      {active.length > 0 && (
        <div data-work-group="active">
          {showNeedsYou && (
            <h2 className="px-3 pt-1.5 text-[11px] font-medium text-muted-foreground">进行中</h2>
          )}
          {active.map((task) => (
            <WorkTaskLink key={task.task_id} task={task} current={current(task)} onActivate={() => onOpenTask(task)} onArchive={onArchiveTask} onDelete={onDeleteTask} />
          ))}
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
            <span>未启动草稿 · {unstarted.length}</span>
          </button>
          {unstartedExpanded && unstarted.map((task) => (
            <WorkTaskLink key={task.task_id} task={task} current={current(task)} onActivate={() => onOpenTask(task)} onArchive={onArchiveTask} onDelete={onDeleteTask} />
          ))}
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
            <span>{waitingHeading(total, waiting.length, paging)}</span>
          </button>
          {waitingExpanded && waiting.map((task) => (
            <WorkTaskLink key={task.task_id} task={task} current={current(task)} onActivate={() => onOpenTask(task)} onArchive={onArchiveTask} onDelete={onDeleteTask} />
          ))}
        </div>
      )}
    </>
  );
}

function SectionState<T>({
  section,
  state,
  empty,
}: {
  section: "open" | "ended" | "schedules";
  state: { items: T[]; error: string | null; missing: boolean; loading: boolean; retry: () => void };
  empty: string;
}) {
  if (state.missing) return <p role="status" className="px-3 py-1.5 text-xs text-muted-foreground">{unavailableCopy(section)}</p>;
  if (state.error) {
    return (
      <div role="alert" className="space-y-1.5 px-3 py-1.5">
        <p className="text-xs text-destructive">{state.error}</p>
        <Button type="button" variant="outline" size="sm" onClick={state.retry}>重试</Button>
      </div>
    );
  }
  if (state.loading && state.items.length === 0) return <p className="px-3 py-1.5 text-xs text-muted-foreground">正在加载…</p>;
  if (state.items.length === 0) return <p className="px-3 py-1.5 text-xs text-muted-foreground">{empty}</p>;
  return null;
}

function More({ loading, onClick }: { loading: boolean; onClick: () => void }) {
  return (
    <div className="px-3 py-1.5">
      <Button type="button" variant="outline" size="sm" disabled={loading} onClick={onClick}>加载更多</Button>
    </div>
  );
}

const TREE_RUNNING_STATUSES = new Set(["running", "executing", "assigned", "planning", "verifying"]);
const TREE_NEEDS_YOU_STATUSES = new Set(["waiting_user", "awaiting_budget"]);

function projectTaskSortBucket(task: TaskInfo): number {
  if (TREE_NEEDS_YOU_STATUSES.has(task.status) || task.group === "needs_you") return 0;
  if (TREE_RUNNING_STATUSES.has(task.status) || isActiveTask(task) || task.status === "waiting" || task.status === "pending") return 1;
  if (task.status === "init" || task.status === "draft") return 2;
  return 3;
}

function sortProjectTreeTasks(tasks: TaskInfo[]): TaskInfo[] {
  return [...tasks].sort((a, b) => {
    const bucketDiff = projectTaskSortBucket(a) - projectTaskSortBucket(b);
    if (bucketDiff !== 0) return bucketDiff;
    return (b.created_at || "").localeCompare(a.created_at || "");
  });
}

function ProjectTaskStatusIndicator({ status }: { status: string }) {
  if (TREE_RUNNING_STATUSES.has(status)) {
    return <Loader2 className="h-3 w-3 shrink-0 motion-safe:animate-spin text-primary" aria-hidden="true" />;
  }
  const color = TREE_NEEDS_YOU_STATUSES.has(status) || status === "pending" || status === "stopped" || status === "stopping" || status === "handing_back"
    ? "bg-warning"
    : status === "completed"
      ? "bg-success"
      : status === "failed"
        ? "bg-destructive"
        : "bg-muted-foreground/70";
  return <span aria-hidden="true" className={cn("h-1.5 w-1.5 shrink-0 rounded-full", color)} />;
}

function ProjectTaskTree({
  project,
  selectedTaskId,
  onOpenTask,
}: {
  project: Project;
  selectedTaskId: string;
  onOpenTask: (taskId: string) => void;
}) {
  const [items, setItems] = useState<TaskInfo[]>([]);
  const [nextBefore, setNextBefore] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const seqRef = useRef(0);

  useEffect(() => {
    const token = ++seqRef.current;
    let alive = true;
    setLoading(true);
    setError(null);
    fetchTasks({ projectId: project.project_id, limit: 50, excludeScheduled: false })
      .then((page) => {
        if (!alive || seqRef.current !== token) return;
        setItems(page.tasks ?? []);
        setNextBefore(page.next_before ?? null);
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (!alive || seqRef.current !== token) return;
        setError(errorText(err));
        setLoading(false);
      });
    return () => { alive = false; };
  }, [project.project_id, project.task_count, project.active_count, reloadToken]);

  const loadMore = () => {
    if (!nextBefore || loadingMore) return;
    const token = ++seqRef.current;
    setLoadingMore(true);
    setError(null);
    fetchTasks({ projectId: project.project_id, limit: 50, before: nextBefore, excludeScheduled: false })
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

  const sorted = useMemo(() => sortProjectTreeTasks(items), [items]);
  const hasMore = Boolean(nextBefore);

  return (
    <div
      role="group"
      aria-label={`${project.name} 的任务`}
      className="ml-3.5 mt-0.5 space-y-0.5 border-l border-border/60 pl-2"
    >
      {loading && items.length === 0 ? (
        <p className="px-2 py-1 text-[11px] text-muted-foreground">正在加载任务…</p>
      ) : error && items.length === 0 ? (
        <div role="alert" className="flex items-center gap-2 px-2 py-1 text-[11px] text-destructive">
          <span className="min-w-0 flex-1 truncate">{error}</span>
          <button
            type="button"
            onClick={() => setReloadToken((n) => n + 1)}
            className={cn("shrink-0 text-foreground underline", FOCUS)}
          >
            重试
          </button>
        </div>
      ) : sorted.length === 0 ? (
        <p className="px-2 py-1 text-[11px] text-muted-foreground">暂无任务</p>
      ) : (
        <>
          {sorted.map((task) => {
            const title = task.name || task.requirement || task.task_id;
            const current = selectedTaskId === task.task_id;
            return (
              <a
                key={task.task_id}
                href={`#work/task/${encodeURIComponent(task.task_id)}`}
                aria-current={current ? "page" : undefined}
                title={title}
                onClick={(event) => {
                  if (!isPlainClick(event)) return;
                  event.preventDefault();
                  onOpenTask(task.task_id);
                }}
                className={cn(
                  "flex w-full items-center gap-1.5 rounded-md px-2 py-1 pointer-coarse:min-h-10 text-[12px] leading-[1.35] transition-colors",
                  current
                    ? "bg-muted/85 font-medium text-foreground"
                    : "text-foreground/80 hover:bg-accent/70 hover:text-foreground",
                  FOCUS,
                )}
              >
                <ProjectTaskStatusIndicator status={task.status} />
                <span className="min-w-0 flex-1 truncate">{title}</span>
              </a>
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
              {loadingMore ? "加载中…" : "加载更多"}
            </button>
          )}
        </>
      )}
    </div>
  );
}
