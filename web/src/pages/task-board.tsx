import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Bot,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Cpu,
  DollarSign,
  FileCode2,
  Folder,
  GitPullRequest,
  Kanban,
  List,
  Loader2,
  Plus,
  RefreshCw,
  Search,
  Sparkles,
  Wrench,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { fetchTasks } from "@/lib/api";
import {
  fetchTaskBoard,
  isDashboardApiUnavailableError,
  mapTaskStatusToBoardColumn,
  normalizeNeedsYouPayload,
  TASK_BOARD_COLUMNS,
  type TaskBoardColumnId,
  type TaskBoardItem,
} from "@/lib/api-dashboard";
import { answerWorkItem } from "@/lib/api-work-items";
import { useWorkLocale } from "@/lib/i18n";
import { startRealtimeTopic } from "@/lib/polling";
import {
  loadTaskBoardState,
  saveTaskBoardState,
  type TaskBoardViewMode,
} from "@/lib/task-board-state";
import { errorText } from "@/lib/use-action";
import { formatUsd } from "@/lib/usage";
import { cn } from "@/lib/utils";

const COLUMN_META: Record<
  TaskBoardColumnId,
  { zh: string; en: string; highlight?: boolean }
> = {
  needs_you: { zh: "待你决策", en: "Needs You", highlight: true },
  in_progress: { zh: "进行中", en: "In Progress" },
  planned: { zh: "计划中", en: "Planned" },
  waiting: { zh: "等待中", en: "Waiting" },
  done: { zh: "已完成", en: "Done" },
};

// Board column display order: Planned -> In Progress -> Needs You (pinned highlight) -> Waiting -> Done
const BOARD_DISPLAY_ORDER: readonly TaskBoardColumnId[] = [
  "planned",
  "in_progress",
  "needs_you",
  "waiting",
  "done",
];

// Grouped list order puts Needs You at the top so operator attention lands there first.
const LIST_DISPLAY_ORDER: readonly TaskBoardColumnId[] = [
  "needs_you",
  "in_progress",
  "waiting",
  "planned",
  "done",
];

function formatElapsedCompact(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) {
    return "—";
  }
  if (seconds < 60) return `${Math.round(seconds)}s`;
  const mins = Math.floor(seconds / 60);
  if (mins < 60) return `${mins}m`;
  const hours = Math.floor(mins / 60);
  const rem = mins % 60;
  return rem > 0 ? `${hours}h${rem}m` : `${hours}h`;
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable;
}

function getCardKey(item: TaskBoardItem): string {
  if (item.card_id) return item.card_id;
  if (item.task_id) return `task:${item.task_id}`;
  if (item.work_item_id) return `work_item:${item.work_item_id}`;
  return `card:${item.title}`;
}

function getCardDomId(item: TaskBoardItem): string {
  return item.task_id || item.work_item_id || getCardKey(item);
}

export interface TaskBoardPageProps {
  projectId?: string;
  onOpenTask: (taskId: string, opts?: { pane?: "chat" | "diff" | "terminal" | "browser"; inspector?: "workers" | "trace" | "collab" }) => void;
  onOpenWorkItem?: (workItemId: string) => void;
  onCreateTask?: () => void;
  className?: string;
}

export function TaskBoardPage({
  projectId: propProjectId,
  onOpenTask,
  onOpenWorkItem,
  onCreateTask,
  className,
}: TaskBoardPageProps) {
  const { tx } = useWorkLocale();
  const initialState = useMemo(() => loadTaskBoardState(), []);

  const [viewMode, setViewMode] = useState<TaskBoardViewMode>(initialState.viewMode);
  const [search, setSearch] = useState(initialState.search);
  const [needsYouOnly, setNeedsYouOnly] = useState(initialState.needsYouOnly);
  const [doneExpanded, setDoneExpanded] = useState(initialState.doneExpanded);
  const [focusedTaskId, setFocusedTaskId] = useState<string | null>(initialState.focusedTaskId);

  const [items, setItems] = useState<TaskBoardItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busyDecisionId, setBusyDecisionId] = useState<string | null>(null);
  const [decisionNotice, setDecisionNotice] = useState("");

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const loadSeqRef = useRef(0);
  const restoredScrollRef = useRef(false);
  const userScrolledRef = useRef(false);

  const effectiveProjectId = propProjectId ?? initialState.projectId;

  // Persist view/filter state continuously
  useEffect(() => {
    saveTaskBoardState({
      viewMode,
      search,
      needsYouOnly,
      doneExpanded,
      focusedTaskId,
      projectId: effectiveProjectId,
    });
  }, [viewMode, search, needsYouOnly, doneExpanded, focusedTaskId, effectiveProjectId]);

  // Restore saved scroll position once initial board items have loaded and rendered
  useEffect(() => {
    if (restoredScrollRef.current || userScrolledRef.current) return;
    if (loading || items.length === 0) return;
    const el = scrollRef.current;
    if (!el) return;
    restoredScrollRef.current = true;
    if (initialState.scrollTop > 0) {
      el.scrollTop = initialState.scrollTop;
    }
  }, [loading, items.length, initialState.scrollTop]);

  const loadBoard = useCallback(async (signal?: AbortSignal) => {
    const seq = ++loadSeqRef.current;
    setError("");
    try {
      const res = await fetchTaskBoard(
        {
          project_id: effectiveProjectId || undefined,
          needs_you_only: needsYouOnly || undefined,
          include_done: true,
          search: search.trim() || undefined,
          limit: 200,
        },
        signal,
      );
      if (signal?.aborted || seq !== loadSeqRef.current) return;
      setItems(res.items);
    } catch (err) {
      if (signal?.aborted || seq !== loadSeqRef.current) return;
      if (isDashboardApiUnavailableError(err)) {
        // Seamless fallback for v2.20.0 backends without /api/v1/dashboard/task_board
        try {
          const legacy = await fetchTasks({
            projectId: effectiveProjectId || undefined,
            query: search.trim() || undefined,
            limit: 100,
          });
          if (signal?.aborted || seq !== loadSeqRef.current) return;
          const mapped: TaskBoardItem[] = (legacy.tasks ?? []).map((t) => {
            const createdMs = Date.parse(t.created_at ?? "");
            const elapsed = Number.isFinite(createdMs) ? Math.max(0, Math.round((Date.now() - createdMs) / 1000)) : null;
            const col = mapTaskStatusToBoardColumn(t.status, t.group === "needs_you", 0);
            return {
              task_id: t.task_id,
              title: t.name || t.requirement || t.task_id,
              requirement: t.requirement,
              status: t.status,
              board_column: col,
              project_id: t.project_id,
              project_tag: t.project_name || null,
              bot_tag: t.manager_name || null,
              active_workers: [],
              active_worker_count: 0,
              diff_changed_files: 0,
              open_comment_count: 0,
              elapsed_seconds: elapsed,
              cost_usd: t.cost?.cost_usd ?? null,
              created_at: t.created_at,
            };
          });
          setItems(needsYouOnly ? mapped.filter((m) => m.board_column === "needs_you") : mapped);
        } catch (fallbackErr) {
          if (!signal?.aborted && seq === loadSeqRef.current) setError(errorText(fallbackErr));
        }
      } else {
        setError(errorText(err));
      }
    } finally {
      if (!signal?.aborted && seq === loadSeqRef.current) setLoading(false);
    }
  }, [effectiveProjectId, needsYouOnly, search]);

  useEffect(() => {
    const ctrl = new AbortController();
    setLoading(true);
    void loadBoard(ctrl.signal);
    const stop = startRealtimeTopic(
      ["dashboard.task_board.updated", "task.changed", "work_item.updated", "work_item.needs_you", "live_worker.state"],
      (sig) => loadBoard(sig),
      { fallbackPollMs: 25_000, immediate: false },
    );
    return () => {
      ctrl.abort();
      stop();
    };
  }, [loadBoard]);

  const openCard = useCallback(
    (
      item: TaskBoardItem,
      opts?: { pane?: "chat" | "diff" | "terminal" | "browser"; inspector?: "workers" | "trace" | "collab" },
    ) => {
      if (item.task_id) {
        if (opts) onOpenTask(item.task_id, opts);
        else onOpenTask(item.task_id);
        return;
      }
      if (item.work_item_id) {
        if (onOpenWorkItem) {
          onOpenWorkItem(item.work_item_id);
        } else if (typeof window !== "undefined") {
          window.location.hash = `#work-items?item=${encodeURIComponent(item.work_item_id)}`;
        }
      }
    },
    [onOpenTask, onOpenWorkItem],
  );

  // Filter client-side as well for instant feedback
  const filteredItems = useMemo(() => {
    const q = search.trim().toLowerCase();
    return items.filter((item) => {
      if (needsYouOnly && item.board_column !== "needs_you") return false;
      if (!q) return true;
      return (
        (item.title ?? "").toLowerCase().includes(q)
        || (item.summary ?? "").toLowerCase().includes(q)
        || (item.task_id ?? "").toLowerCase().includes(q)
        || (item.work_item_id ?? "").toLowerCase().includes(q)
        || (item.project_tag ?? "").toLowerCase().includes(q)
        || (item.bot_tag ?? "").toLowerCase().includes(q)
        || (item.branch ?? "").toLowerCase().includes(q)
      );
    });
  }, [items, needsYouOnly, search]);

  const grouped = useMemo(() => {
    const map: Record<TaskBoardColumnId, TaskBoardItem[]> = {
      planned: [],
      in_progress: [],
      needs_you: [],
      waiting: [],
      done: [],
    };
    for (const item of filteredItems) {
      const col = TASK_BOARD_COLUMNS.includes(item.board_column) ? item.board_column : "planned";
      map[col].push(item);
    }
    return map;
  }, [filteredItems]);

  const orderedVisibleItems = useMemo(() => {
    const order = viewMode === "board" ? BOARD_DISPLAY_ORDER : LIST_DISPLAY_ORDER;
    const flat: TaskBoardItem[] = [];
    for (const col of order) {
      if (col === "done" && !doneExpanded) continue;
      flat.push(...grouped[col]);
    }
    return flat;
  }, [grouped, viewMode, doneExpanded]);

  // Keyboard navigation: J / K / Enter / B / L / F
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey || isEditableElement(e.target)) return;
      const key = e.key.toLowerCase();
      if (key === "j" || key === "k") {
        if (orderedVisibleItems.length === 0) return;
        e.preventDefault();
        const idx = orderedVisibleItems.findIndex(
          (i) => getCardKey(i) === focusedTaskId || (i.task_id && i.task_id === focusedTaskId),
        );
        const nextIdx =
          key === "j"
            ? idx < 0 ? 0 : Math.min(orderedVisibleItems.length - 1, idx + 1)
            : idx <= 0 ? 0 : idx - 1;
        setFocusedTaskId(getCardKey(orderedVisibleItems[nextIdx]));
      } else if (key === "enter" && focusedTaskId) {
        const targetItem = orderedVisibleItems.find(
          (i) => getCardKey(i) === focusedTaskId || (i.task_id && i.task_id === focusedTaskId),
        );
        if (targetItem) {
          e.preventDefault();
          openCard(targetItem);
        }
      } else if (key === "b") {
        e.preventDefault();
        setViewMode("board");
      } else if (key === "l") {
        e.preventDefault();
        setViewMode("list");
      } else if (key === "f") {
        e.preventDefault();
        searchInputRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [focusedTaskId, openCard, orderedVisibleItems]);

  const handleQuickDecision = async (item: TaskBoardItem, optionKey: string) => {
    const ny = normalizeNeedsYouPayload(item.needs_you);
    if (!ny || !ny.item_id || ny.source === "user_gate" || busyDecisionId) return;
    const cardKey = getCardKey(item);
    setBusyDecisionId(cardKey);
    setDecisionNotice("");
    try {
      await answerWorkItem(
        ny.item_id,
        [{ ask_id: ny.ask_id || "default", selected: [optionKey] }],
        {
          ...(typeof ny.version === "number" ? { expected_version: ny.version } : {}),
          via: "dashboard",
        },
      );
      // Optimistically move card from needs_you to in_progress
      setItems((prev) =>
        prev.map((row) =>
          getCardKey(row) === cardKey
            ? { ...row, board_column: "in_progress", needs_you: null }
            : row,
        ),
      );
      setDecisionNotice(tx(`已提交「${item.title}」的决策。`, `Submitted decision for "${item.title}".`));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyDecisionId(null);
    }
  };

  const renderCardSignals = (item: TaskBoardItem, compact = false) => {
    const cardKey = getCardKey(item);
    const cardDomId = getCardDomId(item);
    const primaryWorker = Array.isArray(item.active_workers) ? item.active_workers[0] : undefined;
    const normalizedNy = normalizeNeedsYouPayload(item.needs_you);
    const nyOptions = normalizedNy?.options ?? [];
    const canQuickDecide = Boolean(
      normalizedNy
      && normalizedNy.source !== "user_gate"
      && normalizedNy.item_id
      && nyOptions.length > 0
      && !normalizedNy.multi_select,
    );
    const isBusy = busyDecisionId === cardKey;
    const isFocused = focusedTaskId === cardKey || (Boolean(item.task_id) && focusedTaskId === item.task_id);

    return (
      <article
        key={cardKey}
        data-task-board-card={cardDomId}
        data-board-column={item.board_column}
        data-focused={isFocused ? "true" : "false"}
        tabIndex={0}
        onFocus={() => setFocusedTaskId(cardKey)}
        onClick={() => {
          setFocusedTaskId(cardKey);
          openCard(item);
        }}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            openCard(item);
          }
        }}
        className={cn(
          "group cursor-pointer rounded-xl border bg-card/85 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
          item.board_column === "needs_you"
            ? "border-warning/45 hover:border-warning"
            : "border-border/80 hover:border-primary/50",
          isFocused && "ring-2 ring-primary/60",
          compact ? "flex flex-wrap items-center justify-between gap-2 px-3 py-2" : "flex flex-col gap-2 p-3",
        )}
      >
        {/* Title & Project/Bot tags (Signal 2) */}
        <div className={cn("min-w-0", compact ? "flex flex-1 items-center gap-2" : "space-y-1")}>
          <h3 className="truncate text-xs font-semibold text-foreground" title={item.title}>
            {item.title}
          </h3>
          <div className="flex shrink-0 flex-wrap items-center gap-1">
            {item.project_tag && (
              <Badge variant="outline" className="gap-1 text-[10px]">
                <Folder className="h-2.5 w-2.5 opacity-75" aria-hidden="true" />
                <span className="max-w-[7rem] truncate">{item.project_tag}</span>
              </Badge>
            )}
            {item.bot_tag && (
              <Badge variant="secondary" className="gap-1 text-[10px]">
                <Bot className="h-2.5 w-2.5 opacity-75" aria-hidden="true" />
                <span className="max-w-[7rem] truncate">{item.bot_tag}</span>
              </Badge>
            )}
          </div>
        </div>

        {/* Signal 1: Active Worker count + current tool micro-status */}
        {item.active_worker_count > 0 && (
          <button
            type="button"
            data-card-workers-badge={cardDomId}
            onClick={(e) => {
              e.stopPropagation();
              openCard(item, { inspector: "workers" });
            }}
            className="inline-flex max-w-full items-center gap-1 rounded-md border border-primary/25 bg-primary/10 px-1.5 py-0.5 font-mono text-[10px] text-primary hover:bg-primary/20"
          >
            <Cpu className="h-2.5 w-2.5 shrink-0" aria-hidden="true" />
            <span className="shrink-0 tabular-nums">
              {tx(`${item.active_worker_count} workers`, `${item.active_worker_count} workers`)}
            </span>
            {primaryWorker?.tool_name && (
              <>
                <span aria-hidden="true">·</span>
                <Wrench className="h-2.5 w-2.5 shrink-0" aria-hidden="true" />
                <span className="truncate">{primaryWorker.tool_name}</span>
              </>
            )}
          </button>
        )}

        {/* Signal 3 & Signal 5: PR/CI + Diff changed files + Elapsed/Cost */}
        <div className="flex flex-wrap items-center justify-between gap-1.5 text-[10px]">
          <div className="flex flex-wrap items-center gap-1">
            {item.pr_status && (
              item.pr_status.url ? (
                <a
                  href={item.pr_status.url}
                  target="_blank"
                  rel="noreferrer"
                  onClick={(e) => e.stopPropagation()}
                  data-card-pr-badge={cardDomId}
                >
                  <Badge
                    variant={
                      item.pr_status.ci_state === "success"
                        ? "success"
                        : item.pr_status.ci_state === "failure"
                          ? "destructive"
                          : "warning"
                    }
                    className="gap-1 text-[10px]"
                  >
                    <GitPullRequest className="h-2.5 w-2.5" aria-hidden="true" />
                    <span>{item.pr_status.label}</span>
                  </Badge>
                </a>
              ) : (
                <Badge variant="outline" data-card-pr-badge={cardDomId} className="gap-1 text-[10px]">
                  <GitPullRequest className="h-2.5 w-2.5" aria-hidden="true" />
                  <span>{item.pr_status.label}</span>
                </Badge>
              )
            )}

            {(item.diff_changed_files > 0 || (item.open_comment_count ?? 0) > 0) && (
              <button
                type="button"
                data-card-diff-badge={cardDomId}
                title={
                  (item.open_comment_count ?? 0) > 0
                    ? tx(
                        `变更文件 ${item.diff_changed_files} · 开放批注 ${item.open_comment_count}`,
                        `${item.diff_changed_files} changed files · ${item.open_comment_count} open comments`,
                      )
                    : tx(`变更文件 ${item.diff_changed_files}`, `${item.diff_changed_files} changed files`)
                }
                onClick={(e) => {
                  e.stopPropagation();
                  openCard(item, { pane: "diff" });
                }}
                className="inline-flex items-center gap-1 rounded-md border border-border/80 bg-background/80 px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground hover:border-primary/50 hover:text-foreground"
              >
                <FileCode2 className="h-2.5 w-2.5 text-warning" aria-hidden="true" />
                {item.diff_changed_files > 0 && <span className="tabular-nums">{item.diff_changed_files}</span>}
                {(item.open_comment_count ?? 0) > 0 && (
                  <span data-card-open-comments={cardDomId} className="tabular-nums text-warning">
                    {tx(`${item.open_comment_count} 批注`, `${item.open_comment_count} comments`)}
                  </span>
                )}
              </button>
            )}
          </div>

          <div className="flex items-center gap-2 font-mono text-[10px] text-muted-foreground tabular-nums">
            <span className="inline-flex items-center gap-0.5">
              <Clock className="h-2.5 w-2.5" aria-hidden="true" />
              {formatElapsedCompact(item.elapsed_seconds)}
            </span>
            {item.cost_usd !== null && (
              <span className="inline-flex items-center gap-0.5">
                <DollarSign className="h-2.5 w-2.5" aria-hidden="true" />
                {formatUsd(item.cost_usd)}
              </span>
            )}
          </div>
        </div>

        {/* Signal 4: Inline 1-Click Needs You decision actions or read-only prompt */}
        {normalizedNy && (
          <div
            data-card-needs-you-actions={cardDomId}
            onClick={(e) => {
              if (canQuickDecide) e.stopPropagation();
            }}
            className={cn(
              "flex flex-wrap items-center gap-1.5 border-t border-warning/30 pt-2",
              compact && "w-full",
            )}
          >
            <span className="inline-flex items-center gap-1 text-[10px] font-medium text-warning">
              <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
              <span className="max-w-[14rem] truncate">{normalizedNy.title}</span>
            </span>
            {canQuickDecide && (
              <div className="ml-auto flex flex-wrap items-center gap-1">
                {nyOptions.slice(0, 3).map((opt) => {
                  const isRec = opt.recommended || opt.key === normalizedNy.recommended_key;
                  return (
                    <Button
                      key={opt.key}
                      type="button"
                      size="sm"
                      variant={isRec ? "default" : "outline"}
                      disabled={isBusy}
                      data-quick-decision={`${cardDomId}:${opt.key}`}
                      onClick={() => void handleQuickDecision(item, opt.key)}
                      className="h-6 gap-1 px-2 text-[10px]"
                    >
                      {isBusy ? (
                        <Loader2 className="h-2.5 w-2.5 animate-spin" />
                      ) : isRec ? (
                        <Sparkles className="h-2.5 w-2.5" aria-hidden="true" />
                      ) : null}
                      <span>{opt.label}</span>
                    </Button>
                  );
                })}
              </div>
            )}
          </div>
        )}
      </article>
    );
  };

  return (
    <div
      data-task-board-page=""
      data-view-mode={viewMode}
      className={cn("flex h-full min-h-0 flex-col overflow-hidden bg-background", className)}
    >
      {/* Top Toolbar */}
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-card/70 px-4 py-2.5">
        <div className="flex flex-wrap items-center gap-2">
          <h1 className="text-sm font-semibold text-foreground">
            {tx("任务进度看板", "Task Progress Dashboard")}
          </h1>
          <Badge variant="outline" className="font-mono text-[10px] tabular-nums">
            {filteredItems.length}
          </Badge>
          {grouped.needs_you.length > 0 && (
            <Badge variant="warning" className="gap-1 font-mono text-[10px] tabular-nums">
              <AlertTriangle className="h-2.5 w-2.5" aria-hidden="true" />
              {tx(`${grouped.needs_you.length} 待你决策`, `${grouped.needs_you.length} Needs You`)}
            </Badge>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {/* Search filter */}
          <div className="relative w-44 sm:w-56">
            <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <Input
              ref={searchInputRef}
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder={tx("筛选任务 (F)…", "Filter tasks (F)…")}
              aria-label={tx("筛选任务", "Filter tasks")}
              data-board-search=""
              className="h-7 pl-7 pr-6 text-xs"
            />
            {search && (
              <button
                type="button"
                aria-label={tx("清空筛选", "Clear filter")}
                onClick={() => setSearch("")}
                className="absolute right-1.5 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </div>

          <button
            type="button"
            data-board-needs-you-toggle=""
            aria-pressed={needsYouOnly}
            onClick={() => setNeedsYouOnly((v) => !v)}
            className={cn(
              "inline-flex h-7 items-center gap-1 rounded-md border px-2 text-xs transition-colors",
              needsYouOnly
                ? "border-warning/60 bg-warning/15 font-medium text-warning"
                : "border-border/80 bg-background text-muted-foreground hover:text-foreground",
            )}
          >
            <AlertTriangle className="h-3 w-3" aria-hidden="true" />
            <span>{tx("仅看 Needs You", "Needs You")}</span>
          </button>

          {/* List <-> Board toggle */}
          <div
            role="group"
            aria-label={tx("视图切换", "View switcher")}
            className="inline-flex items-center rounded-md border border-border/80 bg-background p-0.5"
          >
            <button
              type="button"
              data-view-toggle="list"
              aria-pressed={viewMode === "list"}
              title={tx("紧凑分组列表 (L)", "Compact Grouped List (L)")}
              onClick={() => setViewMode("list")}
              className={cn(
                "inline-flex h-6 items-center gap-1 rounded px-2 text-xs transition-colors",
                viewMode === "list"
                  ? "bg-primary/15 font-medium text-primary"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              <List className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{tx("列表", "List")}</span>
            </button>
            <button
              type="button"
              data-view-toggle="board"
              aria-pressed={viewMode === "board"}
              title={tx("五列进度看板 (B)", "5-Column Board (B)")}
              onClick={() => setViewMode("board")}
              className={cn(
                "inline-flex h-6 items-center gap-1 rounded px-2 text-xs transition-colors",
                viewMode === "board"
                  ? "bg-primary/15 font-medium text-primary"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Kanban className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{tx("看板", "Board")}</span>
            </button>
          </div>

          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label={tx("刷新看板", "Refresh board")}
            onClick={() => void loadBoard()}
            className="h-7 w-7 p-0"
          >
            <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} aria-hidden="true" />
          </Button>

          {onCreateTask && (
            <Button type="button" size="sm" onClick={onCreateTask} className="h-7 gap-1 px-2.5 text-xs">
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{tx("新建任务", "New Task")}</span>
            </Button>
          )}
        </div>
      </header>

      {decisionNotice && (
        <div role="status" className="flex shrink-0 items-center justify-between border-b border-success/30 bg-success/10 px-4 py-1.5 text-xs text-success">
          <span className="inline-flex items-center gap-1.5">
            <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
            {decisionNotice}
          </span>
          <button type="button" onClick={() => setDecisionNotice("")} aria-label={tx("关闭提示", "Dismiss")}>
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {error && (
        <div role="alert" className="shrink-0 border-b border-destructive/40 bg-destructive/10 px-4 py-1.5 text-xs text-destructive">
          {error}
        </div>
      )}

      {/* Main Scrollable Content */}
      <div
        ref={scrollRef}
        onScroll={(e) => {
          const top = (e.currentTarget as HTMLDivElement).scrollTop;
          if (restoredScrollRef.current || top > 0) {
            userScrolledRef.current = true;
          }
          saveTaskBoardState({ scrollTop: top });
        }}
        className="min-h-0 flex-1 overflow-auto p-4"
      >
        {loading && items.length === 0 ? (
          <div className="flex h-48 items-center justify-center gap-2 text-xs text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            <span>{tx("加载任务进度看板…", "Loading task board…")}</span>
          </div>
        ) : viewMode === "board" ? (
          <div
            data-board-columns=""
            className="grid min-w-[960px] grid-cols-5 items-start gap-3"
          >
            {BOARD_DISPLAY_ORDER.map((colId) => {
              const meta = COLUMN_META[colId];
              const colItems = grouped[colId];
              const isDone = colId === "done";
              return (
                <section
                  key={colId}
                  data-board-column-section={colId}
                  aria-label={tx(meta.zh, meta.en)}
                  className={cn(
                    "flex flex-col gap-2 rounded-xl border p-2.5",
                    meta.highlight
                      ? "border-warning/45 bg-warning/5"
                      : "border-border/75 bg-card/40",
                  )}
                >
                  <div className="flex items-center justify-between gap-2 px-1">
                    <div className="flex items-center gap-1.5">
                      {isDone && (
                        <button
                          type="button"
                          onClick={() => setDoneExpanded((v) => !v)}
                          aria-expanded={doneExpanded}
                          aria-label={doneExpanded ? tx("折叠已完成", "Collapse Done") : tx("展开已完成", "Expand Done")}
                          className="text-muted-foreground hover:text-foreground"
                        >
                          {doneExpanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                        </button>
                      )}
                      <h2 className={cn("text-xs font-semibold", meta.highlight ? "text-warning" : "text-foreground")}>
                        {tx(meta.zh, meta.en)}
                      </h2>
                    </div>
                    <Badge variant={meta.highlight ? "warning" : "outline"} className="font-mono text-[10px] tabular-nums">
                      {colItems.length}
                    </Badge>
                  </div>

                  {isDone && !doneExpanded ? (
                    <button
                      type="button"
                      onClick={() => setDoneExpanded(true)}
                      className="rounded-lg border border-dashed border-border/70 py-3 text-center text-[11px] text-muted-foreground hover:bg-accent/40 hover:text-foreground"
                    >
                      {tx(`展开 ${colItems.length} 项已完成任务`, `Show ${colItems.length} completed tasks`)}
                    </button>
                  ) : colItems.length === 0 ? (
                    <div className="rounded-lg border border-dashed border-border/60 py-6 text-center text-[11px] text-muted-foreground">
                      {tx("暂无任务", "No tasks")}
                    </div>
                  ) : (
                    <div className="space-y-2">
                      {colItems.map((item) => renderCardSignals(item, false))}
                    </div>
                  )}
                </section>
              );
            })}
          </div>
        ) : (
          <div data-list-groups="" className="mx-auto max-w-5xl space-y-4">
            {LIST_DISPLAY_ORDER.map((colId) => {
              const meta = COLUMN_META[colId];
              const colItems = grouped[colId];
              const isDone = colId === "done";
              if (colItems.length === 0 && !meta.highlight) return null;
              return (
                <section
                  key={colId}
                  data-list-group-section={colId}
                  className="space-y-1.5"
                >
                  <div className="flex items-center justify-between border-b border-border/70 pb-1">
                    <button
                      type="button"
                      onClick={() => isDone && setDoneExpanded((v) => !v)}
                      className="flex items-center gap-1.5 text-xs font-semibold text-foreground"
                    >
                      {isDone && (
                        doneExpanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />
                      )}
                      <span className={meta.highlight ? "text-warning" : undefined}>
                        {tx(meta.zh, meta.en)}
                      </span>
                      <Badge variant={meta.highlight ? "warning" : "outline"} className="font-mono text-[10px] tabular-nums">
                        {colItems.length}
                      </Badge>
                    </button>
                  </div>
                  {(!isDone || doneExpanded) && (
                    <div className="space-y-1.5">
                      {colItems.length === 0 ? (
                        <p className="py-2 text-xs text-muted-foreground">{tx("暂无待处理决策。", "No items waiting on you.")}</p>
                      ) : (
                        colItems.map((item) => renderCardSignals(item, true))
                      )}
                    </div>
                  )}
                </section>
              );
            })}
          </div>
        )}
      </div>

      {/* Subtle keyboard hint footer */}
      <footer className="hidden shrink-0 items-center justify-between border-t border-border/60 bg-card/40 px-4 py-1 text-[10px] text-muted-foreground sm:flex">
        <span>
          {tx("快捷键：J/K 移动 · Enter 打开详情 · B 看板 / L 列表 · F 筛选", "Shortcuts: J/K move · Enter open · B Board / L List · F filter")}
        </span>
      </footer>
    </div>
  );
}
