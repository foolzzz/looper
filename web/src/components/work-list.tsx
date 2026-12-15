import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Folder, Loader2, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { LABEL } from "@/components/registry-ui";
import { ProjectDialog } from "@/components/project-dialog";
import { SandboxExemptBadge } from "@/components/sandbox-exempt-badge";
import { useProjects } from "@/lib/use-projects";
import { isPlainClick, WorkTaskLink } from "@/components/work-row";
import { WorkAgentSessions } from "@/components/work-agent-sessions";
import { WorkCollapsibleSection } from "@/components/work-collapsible-section";
import {
  needsYouHeading,
  operationExists,
  unavailableCopy,
  useWorkSection,
  waitingHeading,
  waitingTotal,
  workAttention,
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
  preferredProjectId,
  onOpenTask,
  onOpenManager,
  onSelectSession,
  onOpenProject,
  onFinder,
  onFind,
}: {
  selection: WorkSelection;
  activeManagerSessionId?: string;
  sessionRefreshToken?: number;
  preferredProjectId: string | null;
  onOpenTask: (taskId: string) => void;
  onOpenManager: (managerId?: string) => void;
  onSelectSession?: (managerId: string, sessionId: string) => void;
  onOpenProject?: (projectId: string) => void;
  onFinder: (available: boolean) => void;
  onFind: () => void;
}) {
  const { projects, projectsRoot, error: projectsError } = useProjects();
  const open = useWorkSection<WorkTask>("open", true);
  const [projectFilter, setProjectFilter] = useState(() => workStorage.filters().project);
  const [statusFilter, setStatusFilter] = useState(() => workStorage.filters().status);
  const ended = useWorkSection<WorkTask>("ended", true, projectFilter, statusFilter);
  const [waitingOpen, setWaitingOpen] = useState(false);
  const [finder, setFinder] = useState<boolean | null>(null);
  const [creatingProject, setCreatingProject] = useState(false);
  const scroller = useRef<HTMLDivElement>(null);
  const newSessionBtnRef = useRef<HTMLButtonElement>(null);
  const restored = useRef(false);
  const scrollTarget = useRef(workStorage.scroll());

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

  const navigateProject = (projectId: string) => {
    saveScroll();
    if (onOpenProject) {
      onOpenProject(projectId);
    } else {
      window.location.hash = `projects/${encodeURIComponent(projectId)}`;
    }
  };

  const selectedTaskId = selection.kind === "task" ? selection.taskId : "";
  const selectedInOpen = Boolean(selectedTaskId && open.items.some((task) => task.task_id === selectedTaskId));
  const selectedInEnded = Boolean(selectedTaskId && ended.items.some((task) => task.task_id === selectedTaskId));
  const openDefaultExpanded = open.items.length > 0 || Boolean(open.error) || open.missing;

  return (
    <div className="flex h-full min-h-0 flex-col bg-background">
      <div ref={scroller} aria-label="工作台任务" onScroll={saveScroll} className="min-h-0 flex-1 overflow-y-auto overscroll-contain py-1">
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

        <WorkCollapsibleSection
          id="projects"
          title="项目"
          count={projects && projects.length > 0 ? projects.length : undefined}
          defaultOpen={true}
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
                const href = `#projects/${encodeURIComponent(p.project_id)}`;
                return (
                  <a
                    key={p.project_id}
                    href={href}
                    onClick={(event) => {
                      if (!isPlainClick(event)) return;
                      event.preventDefault();
                      navigateProject(p.project_id);
                    }}
                    title={`${p.name}${p.work_dir ? ` — ${p.work_dir}` : ""}\n${p.task_count} ${p.task_count === 1 ? "task" : "tasks"}, ${p.active_count} active`}
                    className={cn(
                      "flex w-full items-center gap-2 rounded-lg px-2 py-1.5 pointer-coarse:min-h-11 text-xs text-foreground/85 transition-colors hover:bg-accent/75 hover:text-foreground",
                      FOCUS,
                    )}
                  >
                    <Folder className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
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
                );
              })}
            </div>
          )}
        </WorkCollapsibleSection>

        <WorkCollapsibleSection
          id="active"
          title="进行中"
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
            onToggleWaiting={() => setWaitingOpen((openNow) => !openNow)}
            onOpenTask={openTask}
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
            <WorkTaskLink key={task.task_id} task={task} current={selection.kind === "task" && selection.taskId === task.task_id} onActivate={() => openTask(task)} />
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
  onToggleWaiting,
  onOpenTask,
}: {
  tasks: WorkTask[];
  paging: boolean;
  counts: Record<string, number> | null;
  needsYouTotal: number | null;
  selection: WorkSelection;
  waitingOpen: boolean;
  onToggleWaiting: () => void;
  onOpenTask: (task: WorkTask) => void;
}) {
  const needsYou = tasks.filter((task) => workAttention(task) === "needs_you");
  const active = tasks.filter((task) => workAttention(task) === "active");
  const waiting = tasks.filter((task) => workAttention(task) === "waiting");
  const selectedId = selection.kind === "task" ? selection.taskId : "";
  const selectedInWaiting = waiting.some((task) => task.task_id === selectedId);
  const waitingExpanded = waitingOpen || selectedInWaiting;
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
            <WorkTaskLink key={task.task_id} task={task} current={current(task)} onActivate={() => onOpenTask(task)} />
          ))}
        </div>
      )}
      {active.length > 0 && (
        <div data-work-group="active">
          {showNeedsYou && (
            <h2 className="px-3 pt-1.5 text-[11px] font-medium text-muted-foreground">进行中</h2>
          )}
          {active.map((task) => (
            <WorkTaskLink key={task.task_id} task={task} current={current(task)} onActivate={() => onOpenTask(task)} />
          ))}
        </div>
      )}
      {showWaiting && (
        <div data-work-group="waiting">
          <button
            type="button"
            aria-expanded={waitingExpanded}
            onClick={() => { if (!selectedInWaiting) onToggleWaiting(); }}
            className={`flex w-full items-center px-3 py-1.5 text-left text-xs font-medium text-muted-foreground hover:text-foreground pointer-coarse:min-h-11 ${FOCUS}`}
          >
            {waitingHeading(total, waiting.length, paging)}
          </button>
          {waitingExpanded && waiting.map((task) => (
            <WorkTaskLink key={task.task_id} task={task} current={current(task)} onActivate={() => onOpenTask(task)} />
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
