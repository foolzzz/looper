import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { LABEL } from "@/components/registry-ui";
import { useProjects } from "@/lib/use-projects";
import { isPlainClick, WorkTaskLink } from "@/components/work-row";
import {
  createDraft,
  DRAFTS_UNAVAILABLE,
  FIND_UNAVAILABLE,
  isMissingOperation,
  needsYouHeading,
  operationExists,
  scheduleSummary,
  unavailableCopy,
  useWorkSection,
  waitingHeading,
  waitingTotal,
  workAttention,
  workStorage,
  type WorkSchedule,
  type WorkTask,
} from "@/lib/work";
import { errorText } from "@/lib/use-action";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const FILTER = `h-9 w-full pointer-coarse:h-11 rounded-md border border-input bg-transparent px-2 text-sm text-foreground ${FOCUS}`;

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
  preferredProjectId,
  onOpenTask,
  onOpenManager,
  onFinder,
  onFind,
}: {
  selection: { kind: "manager" } | { kind: "task"; taskId: string };
  preferredProjectId: string | null;
  onOpenTask: (taskId: string) => void;
  onOpenManager: () => void;
  onFinder: (available: boolean) => void;
  onFind: () => void;
}) {
  const { projects } = useProjects();
  const open = useWorkSection<WorkTask>("open", true);
  const schedules = useWorkSection<WorkSchedule>("schedules", true);
  const [projectFilter, setProjectFilter] = useState(() => workStorage.filters().project);
  const [statusFilter, setStatusFilter] = useState(() => workStorage.filters().status);
  const ended = useWorkSection<WorkTask>("ended", true, projectFilter, statusFilter);
  const [waitingOpen, setWaitingOpen] = useState(false);
  const [drafts, setDrafts] = useState<boolean | null>(null);
  const [finder, setFinder] = useState<boolean | null>(null);
  const [draftError, setDraftError] = useState("");
  const [creating, setCreating] = useState(false);
  const scroller = useRef<HTMLDivElement>(null);
  const newButton = useRef<HTMLButtonElement>(null);
  const restored = useRef(false);
  const scrollTarget = useRef(workStorage.scroll());

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    operationExists("/api/v1/tasks/create_draft", ctrl.signal).then(
      (ok) => { if (live) setDrafts(ok); },
      () => { if (live) setDrafts(null); },
    );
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
    if (!el || restored.current || !open.ready || !schedules.ready || !ended.ready) return;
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
  }, [open.ready, schedules.ready, ended.ready]);

  const saveScroll = () => {
    if (scroller.current && scroller.current.clientHeight > 0 && restored.current) workStorage.setScroll(scroller.current.scrollTop);
  };
  const projectId = preferredProjectId || workStorage.lastProject() || projects?.[0]?.project_id || "";
  const draftReason = drafts === false
    ? DRAFTS_UNAVAILABLE
    : !projectId && projects !== null
      ? "请先创建项目，再新建草稿任务。"
      : draftError;

  const onNew = async () => {
    const id = preferredProjectId || workStorage.lastProject() || projects?.[0]?.project_id || "";
    if (!id || drafts === false || creating) return;
    setCreating(true);
    setDraftError("");
    try {
      const draft = await createDraft(id);
      workStorage.setLastProject(draft.project_id || id);
      onOpenTask(draft.task_id);
      open.retry();
    } catch (err) {
      if (isMissingOperation(err)) setDrafts(false);
      else setDraftError(errorText(err));
    } finally {
      setCreating(false);
    }
  };

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.repeat || event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || event.key.toLowerCase() !== "n") return;
      const target = document.activeElement;
      if (target instanceof HTMLElement && (target.isContentEditable || target.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"]'))) return;
      if (document.querySelector('[role="dialog"]') || newButton.current?.disabled) return;
      event.preventDefault();
      newButton.current?.click();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const openTask = (task: WorkTask) => {
    saveScroll();
    if (task.project_id) workStorage.setLastProject(task.project_id);
    onOpenTask(task.task_id);
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="shrink-0 space-y-2 border-b border-border p-3">
        <h1 className="text-lg font-semibold">工作台</h1>
        <Button ref={newButton} type="button" className="w-full" disabled={drafts === false || !projectId || creating} onClick={() => void onNew()}
          aria-describedby={draftReason ? "work-draft-reason" : undefined}>
          新建任务
        </Button>
        {draftReason && <p id="work-draft-reason" className="text-xs text-muted-foreground">{draftReason}</p>}
        <Input
          readOnly={finder !== false}
          disabled={finder === false}
          aria-label="查找任务"
          placeholder="查找任务"
          aria-describedby={finder === false ? "work-find-reason" : undefined}
          onKeyDown={(event) => {
            if (finder !== false && (event.key === "Enter" || event.key === " ")) { event.preventDefault(); onFind(); }
          }}
          onClick={() => { if (finder !== false) onFind(); }}
        />
        {finder === false && <p id="work-find-reason" className="text-xs text-muted-foreground">{FIND_UNAVAILABLE}</p>}
        <a
          href="#work/manager"
          aria-current={selection.kind === "manager" ? "page" : undefined}
          onClick={(event) => {
            if (!isPlainClick(event)) return;
            event.preventDefault();
            saveScroll();
            onOpenManager();
          }}
          className={`flex items-center rounded-md px-3 py-2 text-sm font-medium pointer-coarse:min-h-11 ${FOCUS} ${selection.kind === "manager" ? "bg-primary/10 text-primary" : "hover:bg-accent"}`}
        >
          管家
        </a>
      </div>
      <div ref={scroller} aria-label="工作台任务" onScroll={saveScroll} className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        <section aria-label="进行中任务" aria-busy={open.loading} className="border-b border-border pb-2">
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
        </section>
        <section aria-label="定时任务" aria-busy={schedules.loading} className="border-b border-border pb-2">
          <SectionState section="schedules" state={schedules} empty="暂无定时任务" />
          {schedules.items.length > 0 && (
            <a
              href="#schedules"
              data-schedules-entry=""
              className={`my-1 flex w-full items-center rounded-md px-3 py-2 text-sm pointer-coarse:min-h-11 ${FOCUS} hover:bg-accent`}
            >
              {scheduleSummary(schedules.failingTotal, schedules.items, Boolean(schedules.next))}
            </a>
          )}
        </section>
        <section aria-label="最近完成" aria-busy={ended.loading} className="pb-3">
          <h2 className="px-3 pt-3 text-xs font-medium text-muted-foreground">最近完成</h2>
          <div className="grid grid-cols-2 gap-2 px-3 pb-2">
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
        </section>
      </div>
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
  selection: { kind: "manager" } | { kind: "task"; taskId: string };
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
          <h2 className="px-3 pt-3 text-xs font-medium text-muted-foreground">{needsYouHeading(needsYouTotal, needsYou.length, paging)}</h2>
          {needsYou.map((task) => (
            <WorkTaskLink key={task.task_id} task={task} current={current(task)} onActivate={() => onOpenTask(task)} />
          ))}
        </div>
      )}
      {active.length > 0 && (
        <div data-work-group="active">
          <h2 className="px-3 pt-3 text-xs font-medium text-muted-foreground">进行中</h2>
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
            className={`flex w-full items-center px-3 py-2 text-left text-sm font-medium pointer-coarse:min-h-11 ${FOCUS}`}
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
  if (state.missing) return <p role="status" className="px-3 py-2 text-sm text-muted-foreground">{unavailableCopy(section)}</p>;
  if (state.error) {
    return (
      <div role="alert" className="space-y-2 px-3 py-2">
        <p className="text-sm text-destructive">{state.error}</p>
        <Button type="button" variant="outline" onClick={state.retry}>重试</Button>
      </div>
    );
  }
  if (state.loading && state.items.length === 0) return <p className="px-3 py-2 text-sm text-muted-foreground">正在加载…</p>;
  if (state.items.length === 0) return <p className="px-3 py-2 text-sm text-muted-foreground">{empty}</p>;
  return null;
}

function More({ loading, onClick }: { loading: boolean; onClick: () => void }) {
  return (
    <div className="px-3 py-2">
      <Button type="button" variant="outline" disabled={loading} onClick={onClick}>加载更多</Button>
    </div>
  );
}
