import { useState, type MouseEvent } from "react";
import { ChevronDown, ChevronRight, Cpu, Folder, ShieldCheck } from "lucide-react";
import { liveWorkerStateDotClass, liveWorkerStateLabel } from "@/components/live-worker-panel";
import { isPlainClick } from "@/components/work-row";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
import type { WorkerTreeNode } from "@/lib/api-sessions";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { workManagerSub, workTaskSub } from "@/lib/work";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const MAX_RENDER_DEPTH = 4;

export interface SessionWorkerTreeItem {
  dispatch_id: string;
  parent_dispatch_id: string | null;
  tree_depth: number;
  seat_key: string;
  title: string;
  role_kind: string;
  state: string;
  project_id: string | null;
  project_name?: string | null;
  rawWorker?: LiveWorkerSummary;
  children: SessionWorkerTreeItem[];
}

/**
 * Assemble flat `LiveWorkerSummary[]` into a cycle-safe recursive hierarchy (depth 1..4).
 * Orphan rows whose `parent_dispatch_id` is absent are promoted to depth 1.
 */
export function buildWorkerHierarchy(
  workers: LiveWorkerSummary[],
  projectNames?: ReadonlyMap<string, string>,
): SessionWorkerTreeItem[] {
  const byId = new Map<string, SessionWorkerTreeItem>();
  const childrenMap = new Map<string | null, string[]>();

  for (const w of workers) {
    const pid = w.parent_dispatch_id ? String(w.parent_dispatch_id) : null;
    const projectId = w.project_id ? String(w.project_id) : null;
    byId.set(w.dispatch_id, {
      dispatch_id: w.dispatch_id,
      parent_dispatch_id: pid,
      tree_depth: typeof w.tree_depth === "number" && w.tree_depth >= 1 ? w.tree_depth : 1,
      seat_key: w.seat_key,
      title: w.title || w.seat_key,
      role_kind: w.role_kind,
      state: w.state,
      project_id: projectId,
      project_name: projectId ? (projectNames?.get(projectId) ?? projectId) : null,
      rawWorker: w,
      children: [],
    });
    const list = childrenMap.get(pid) ?? [];
    list.push(w.dispatch_id);
    childrenMap.set(pid, list);
  }

  const rootIds: string[] = [];
  for (const [id, node] of byId.entries()) {
    if (!node.parent_dispatch_id || !byId.has(node.parent_dispatch_id) || node.parent_dispatch_id === id) {
      rootIds.push(id);
    }
  }

  const attach = (id: string, depth: number, ancestors: Set<string>): SessionWorkerTreeItem => {
    const base = byId.get(id)!;
    const nextAnc = new Set(ancestors);
    nextAnc.add(id);
    const kids: SessionWorkerTreeItem[] = [];
    if (depth < MAX_RENDER_DEPTH) {
      for (const childId of childrenMap.get(id) ?? []) {
        if (nextAnc.has(childId)) continue;
        kids.push(attach(childId, depth + 1, nextAnc));
      }
    }
    return { ...base, tree_depth: depth, children: kids };
  };

  return rootIds.map((id) => attach(id, 1, new Set()));
}

/** Convert server `WorkerTreeNode[]` (from `sessions.tree`) into `SessionWorkerTreeItem[]`. */
export function fromServerWorkerNodes(nodes: WorkerTreeNode[]): SessionWorkerTreeItem[] {
  const convert = (node: WorkerTreeNode, depth: number): SessionWorkerTreeItem => ({
    dispatch_id: node.dispatch_id,
    parent_dispatch_id: node.parent_dispatch_id,
    tree_depth: Math.min(MAX_RENDER_DEPTH, Math.max(1, node.tree_depth || depth)),
    seat_key: node.seat_key,
    title: node.title || node.seat_key,
    role_kind: node.role_kind,
    state: node.state,
    project_id: node.project_id,
    project_name: node.project_name,
    children: depth < MAX_RENDER_DEPTH ? (node.children ?? []).map((c) => convert(c, depth + 1)) : [],
  });
  return nodes.map((n) => convert(n, 1));
}

function workerHref(
  taskId: string | null | undefined,
  dispatchId: string,
  botId?: string | null,
  chatSessionId?: string | null,
): string {
  if (taskId) return `#work/${workTaskSub(taskId, `live-${dispatchId}`)}`;
  return `#work/${workManagerSub(botId || "manager", chatSessionId || undefined)}`;
}

function WorkerTreeBranch({
  node,
  taskId,
  botId,
  chatSessionId,
  rootProjectId,
  isCurrentTask,
  selectedDispatchId,
  onSelectWorker,
}: {
  node: SessionWorkerTreeItem;
  taskId?: string | null;
  botId?: string | null;
  chatSessionId?: string | null;
  rootProjectId?: string | null;
  isCurrentTask: boolean;
  selectedDispatchId: string | null;
  onSelectWorker?: (node: SessionWorkerTreeItem) => void;
}) {
  const { locale, tx } = useWorkLocale();
  const [expanded, setExpanded] = useState(true);
  const hasChildren = node.children.length > 0;
  const isSelected = isCurrentTask && selectedDispatchId === node.dispatch_id;
  const showProjectTag = Boolean(node.project_id && node.project_id !== rootProjectId);
  const label = node.seat_key || node.title;
  const stateText = liveWorkerStateLabel(node.state as LiveWorkerSummary["state"], locale);
  const stateLabel =
    node.role_kind === "review" && node.rawWorker?.review_mode === "async"
      ? `${tx("跟审", "Shadow")} · ${stateText}`
      : stateText;

  const handleToggle = (event: MouseEvent<HTMLButtonElement>) => {
    event.preventDefault();
    event.stopPropagation();
    setExpanded((prev) => !prev);
  };

  return (
    <div
      data-session-worker-node={node.dispatch_id}
      data-tree-depth={node.tree_depth}
      className="space-y-0.5"
    >
      <div className="flex min-w-0 items-center gap-0.5">
        {hasChildren ? (
          <button
            type="button"
            data-worker-branch-toggle={node.dispatch_id}
            aria-expanded={expanded}
            aria-label={
              expanded
                ? tx(`收起 ${label} 的子 Worker`, `Collapse child workers of ${label}`)
                : tx(`展开 ${label} 的子 Worker`, `Expand child workers of ${label}`)
            }
            onClick={handleToggle}
            className={cn(
              "flex h-5 w-4 shrink-0 pointer-coarse:h-11 pointer-coarse:w-8 items-center justify-center rounded text-muted-foreground/80 transition-colors hover:bg-accent hover:text-foreground",
              FOCUS,
            )}
          >
            {expanded
              ? <ChevronDown className="h-3 w-3" aria-hidden="true" />
              : <ChevronRight className="h-3 w-3" aria-hidden="true" />}
          </button>
        ) : (
          <span className="h-5 w-1.5 shrink-0" aria-hidden="true" />
        )}
        <a
          href={workerHref(taskId, node.dispatch_id, botId, chatSessionId)}
          data-task-agent-kind="live_worker"
          data-task-agent-task={taskId || undefined}
          data-live-worker-seat={node.seat_key}
          data-live-worker-dispatch={node.dispatch_id}
          aria-current={isSelected ? "true" : undefined}
          title={`${label} · ${stateLabel}${showProjectTag ? ` · #${node.project_name || node.project_id}` : ""}`}
          onClick={(event) => {
            if (!onSelectWorker || !isPlainClick(event)) return;
            event.preventDefault();
            onSelectWorker(node);
          }}
          className={cn(
            "flex min-w-0 flex-1 items-center gap-1.5 rounded-md px-1.5 py-1 text-left text-[11px] transition-colors pointer-coarse:min-h-11",
            FOCUS,
            isSelected
              ? "bg-primary/12 font-medium text-primary"
              : "text-foreground/85 hover:bg-accent/70 hover:text-foreground",
          )}
        >
          <span
            className={cn(
              "h-1.5 w-1.5 shrink-0 rounded-full",
              liveWorkerStateDotClass(node.state as LiveWorkerSummary["state"]),
            )}
            aria-hidden="true"
          />
          {node.role_kind === "review" ? (
            <ShieldCheck className="h-3 w-3 shrink-0 text-warning" aria-hidden="true" />
          ) : (
            <Cpu className="h-3 w-3 shrink-0 text-muted-foreground" aria-hidden="true" />
          )}
          <span className="min-w-0 flex-1 truncate font-mono text-[11px]">{label}</span>
          {showProjectTag && (
            <span
              data-worker-project-badge={node.project_id || undefined}
              className="inline-flex max-w-[6rem] shrink-0 items-center gap-0.5 truncate rounded bg-muted/75 px-1 py-0 text-[10px] text-muted-foreground"
            >
              <Folder className="h-2.5 w-2.5 shrink-0 opacity-70" aria-hidden="true" />
              <span className="truncate">{node.project_name || node.project_id}</span>
            </span>
          )}
          <span className="shrink-0 text-[10px] text-muted-foreground">{stateLabel}</span>
        </a>
      </div>

      {hasChildren && expanded && (
        <div
          role="group"
          data-worker-children-of={node.dispatch_id}
          className="ml-3 space-y-0.5 border-l border-border/60 pl-1.5"
        >
          {node.children.map((child) => (
            <WorkerTreeBranch
              key={child.dispatch_id}
              node={child}
              taskId={taskId}
              botId={botId}
              chatSessionId={chatSessionId}
              rootProjectId={rootProjectId}
              isCurrentTask={isCurrentTask}
              selectedDispatchId={selectedDispatchId}
              onSelectWorker={onSelectWorker}
            />
          ))}
        </div>
      )}
    </div>
  );
}

/** Recursive Depth 1..4 Worker Session tree rendered inside Bot Sessions and Task trees. */
export function WorkSessionTree({
  nodes,
  taskId,
  botId,
  chatSessionId,
  rootProjectId,
  isCurrentTask = false,
  selectedDispatchId = null,
  onSelectWorker,
  className,
}: {
  nodes: SessionWorkerTreeItem[];
  taskId?: string | null;
  botId?: string | null;
  chatSessionId?: string | null;
  rootProjectId?: string | null;
  isCurrentTask?: boolean;
  selectedDispatchId?: string | null;
  onSelectWorker?: (node: SessionWorkerTreeItem) => void;
  className?: string;
}) {
  if (nodes.length === 0) return null;
  return (
    <div data-work-session-tree="" className={cn("space-y-0.5", className)}>
      {nodes.map((node) => (
        <WorkerTreeBranch
          key={node.dispatch_id}
          node={node}
          taskId={taskId}
          botId={botId}
          chatSessionId={chatSessionId}
          rootProjectId={rootProjectId}
          isCurrentTask={isCurrentTask}
          selectedDispatchId={selectedDispatchId}
          onSelectWorker={onSelectWorker}
        />
      ))}
    </div>
  );
}
