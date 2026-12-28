import { useCallback, useMemo, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  BellRing,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  ListChecks,
  Loader2,
  PlayCircle,
  RefreshCw,
  X,
  XCircle,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { NeedsYouCard } from "@/components/needs-you-card";
import {
  cancelWorkItem,
  doneWorkItem,
  isFeatureUnavailableError,
  isVersionConflictError,
  listWorkItems,
  type WorkItem,
} from "@/lib/api-work-items";
import { useWorkLocale } from "@/lib/i18n";
import { useRealtimeTopic } from "@/lib/polling";
import { errorText } from "@/lib/use-action";
import { useLedger } from "@/lib/use-ledger";
import { useWaitingGates } from "@/lib/use-waiting-gates";
import { cn } from "@/lib/utils";

const WORK_ITEM_TOPICS = ["work_item.updated", "work_item.needs_you"] as const;

type WorkItemsFilter = "all" | "needs_you" | "open" | "done";

function parseQuery(query: string): { filter: WorkItemsFilter; itemId: string } {
  const params = new URLSearchParams(query);
  const rawStatus = params.get("status");
  const filter: WorkItemsFilter =
    rawStatus === "needs_you" || rawStatus === "open" || rawStatus === "done" ? rawStatus : "all";
  const itemId = params.get("item")?.trim() ?? "";
  return { filter, itemId };
}

function buildQuery(filter: WorkItemsFilter, itemId: string): string {
  const params = new URLSearchParams();
  if (filter !== "all") params.set("status", filter);
  if (itemId) params.set("item", itemId);
  return params.toString();
}

function formatCountdown(iso: string | null, tx: (zh: string, en: string) => string): string {
  if (!iso) return "";
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return "";
  const diffMs = ts - Date.now();
  if (diffMs <= 0) return tx("即将唤醒", "Due now");
  const mins = Math.floor(diffMs / 60_000);
  if (mins < 60) return tx(`${mins} 分钟后唤醒`, `Wakes in ${mins}m`);
  const hours = Math.floor(mins / 60);
  if (hours < 24) return tx(`${hours} 小时后唤醒`, `Wakes in ${hours}h`);
  const days = Math.floor(hours / 24);
  return tx(`${days} 天后唤醒`, `Wakes in ${days}d`);
}

function wakeSourceLabel(kind: string | null, tx: (zh: string, en: string) => string): string {
  switch (kind) {
    case "automation":
      return tx("自动化触发", "Automation");
    case "watch":
      return tx("PR 监控", "Watch");
    case "webhook":
      return tx("Webhook", "Webhook");
    case "timer":
      return tx("定时回查", "Timer");
    default:
      return tx("等待唤醒", "Wake pending");
  }
}

export interface WorkItemsPageProps {
  query?: string;
  onQuery?: (query: string) => void;
}

/**
 * Unified full-width Work Items view (#work-items and #work/view/work-items).
 * On-demand only: fetches `/api/v1/work_items/list` ONLY when this view is mounted.
 */
export function WorkItemsPage({ query = "", onQuery }: WorkItemsPageProps) {
  const { tx } = useWorkLocale();
  const waitingGates = useWaitingGates();
  const ledger = useLedger();

  const { filter, itemId: focusedItemId } = parseQuery(query);
  const [items, setItems] = useState<WorkItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [doneExpanded, setDoneExpanded] = useState(filter === "done");
  const isDoneExpanded = filter === "done" || doneExpanded;

  const loadItems = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const res = await listWorkItems({ limit: 100 }, signal);
      if (signal?.aborted) return;
      setUnavailable(false);
      setItems(res.items ?? []);
    } catch (err) {
      if (signal?.aborted) return;
      if (isFeatureUnavailableError(err)) {
        setUnavailable(true);
        setItems([]);
        setError(null);
      } else {
        setError(errorText(err));
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useRealtimeTopic(WORK_ITEM_TOPICS, (signal) => loadItems(signal), {
    enabled: !unavailable,
    fallbackPollMs: 30_000,
  });

  const groups = useMemo(() => {
    const needsYou: WorkItem[] = [];
    const inProgress: WorkItem[] = [];
    const waiting: WorkItem[] = [];
    const planned: WorkItem[] = [];
    const done: WorkItem[] = [];
    for (const item of items) {
      if (item.status === "needs_you") needsYou.push(item);
      else if (item.status === "in_progress") inProgress.push(item);
      else if (item.status === "waiting") waiting.push(item);
      else if (item.status === "planned") planned.push(item);
      else done.push(item);
    }
    return { needsYou, inProgress, waiting, planned, done };
  }, [items]);

  const openTotal = groups.needsYou.length + groups.inProgress.length + groups.waiting.length + groups.planned.length;

  const setFilter = (next: WorkItemsFilter) => {
    const q = buildQuery(next, "");
    if (onQuery) onQuery(q);
    else if (typeof window !== "undefined") {
      window.location.hash = q ? `#work-items?${q}` : "#work-items";
    }
  };

  const handleAnswered = useCallback(
    (updated: WorkItem, woke: boolean) => {
      setItems((prev) => prev.map((it) => (it.item_id === updated.item_id ? updated : it)));
      setNotice(
        woke
          ? tx("已提交决定并唤醒继续执行。", "Decision submitted and owner woken.")
          : tx("已提交决定，事项已推进。", "Decision submitted and work item advanced."),
      );
      window.dispatchEvent(new Event("looper:attention-changed"));
    },
    [tx],
  );

  const handleStatusAction = async (item: WorkItem, action: "done" | "cancel") => {
    if (busyId) return;
    setBusyId(item.item_id);
    setError(null);
    try {
      const res =
        action === "done"
          ? await doneWorkItem(item.item_id, { expected_version: item.version })
          : await cancelWorkItem(item.item_id, { expected_version: item.version });
      setItems((prev) => prev.map((it) => (it.item_id === res.item.item_id ? res.item : it)));
      window.dispatchEvent(new Event("looper:attention-changed"));
    } catch (err) {
      if (isVersionConflictError(err)) {
        setError(
          tx(
            "事项版本已变化，已为你重新加载最新状态。",
            "Work item version changed elsewhere. Reloading latest state.",
          ),
        );
        void loadItems();
      } else {
        setError(errorText(err));
      }
    } finally {
      setBusyId(null);
    }
  };

  const filterTabs: { id: WorkItemsFilter; zh: string; en: string; count: number; highlight?: boolean }[] = [
    { id: "all", zh: "全部", en: "All", count: items.length },
    { id: "needs_you", zh: "等你拍板", en: "Needs you", count: groups.needsYou.length, highlight: groups.needsYou.length > 0 },
    { id: "open", zh: "进行中", en: "Open", count: openTotal },
    { id: "done", zh: "已完成", en: "Done", count: groups.done.length },
  ];

  const showNeedsYou = filter === "all" || filter === "needs_you" || filter === "open";
  const showOpenRest = filter === "all" || filter === "open";
  const showDone = filter === "all" || filter === "done";

  return (
    <div data-work-items-page="" className="mx-auto max-w-5xl space-y-5 p-4 sm:p-6">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <h1 className="flex items-center gap-2 text-xl font-semibold text-foreground">
            <ListChecks className="h-5 w-5 shrink-0 text-primary" aria-hidden="true" />
            <span>{tx("工作项", "Work Items")}</span>
          </h1>
          <p className="text-xs text-muted-foreground">
            {tx(
              "统一聚合待你拍板、进行中、等待唤醒与已完结的工作事项。",
              "Unified queue for decisions needing you, active work, waiting wake-ups, and completed items.",
            )}
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          {waitingGates !== null && waitingGates > 0 && (
            <a
              href="#gates"
              className="inline-flex h-8 items-center gap-1.5 rounded-md border border-warning/35 bg-warning/10 px-2.5 text-xs font-medium text-warning transition-colors hover:bg-warning/20 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
            >
              <span>{tx(`待确认门禁 (${waitingGates})`, `User Gates (${waitingGates})`)}</span>
              <ArrowRight className="h-3 w-3" aria-hidden="true" />
            </a>
          )}
          {ledger.enabled && (
            <a
              href="#ledger"
              className="inline-flex h-8 items-center gap-1.5 rounded-md border border-border bg-card px-2.5 text-xs font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
            >
              <span>{tx("账本", "Ledger")}</span>
              {ledger.count !== null && ledger.count > 0 && (
                <Badge variant="warning" className="h-4 min-w-4 justify-center px-1 py-0 text-[10px] leading-none tabular-nums">
                  {ledger.count > 99 ? "99+" : ledger.count}
                </Badge>
              )}
            </a>
          )}
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={loading}
            onClick={() => void loadItems()}
            aria-label={tx("刷新工作项", "Refresh work items")}
            className="h-8 gap-1.5 text-xs pointer-coarse:min-h-11"
          >
            <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} aria-hidden="true" />
            <span>{tx("刷新", "Refresh")}</span>
          </Button>
        </div>
      </header>

      <div
        role="group"
        aria-label={tx("工作项状态筛选", "Filter work items")}
        className="flex flex-wrap items-center gap-1.5"
      >
        {filterTabs.map((tab) => {
          const active = filter === tab.id;
          return (
            <button
              key={tab.id}
              type="button"
              aria-pressed={active}
              data-work-items-filter={tab.id}
              onClick={() => setFilter(tab.id)}
              className={cn(
                "inline-flex h-8 items-center gap-1.5 rounded-lg border px-3 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11",
                active
                  ? "border-primary/40 bg-primary/10 text-primary"
                  : "border-border bg-card text-muted-foreground hover:bg-accent hover:text-foreground",
              )}
            >
              <span>{tx(tab.zh, tab.en)}</span>
              <span
                className={cn(
                  "rounded-full px-1.5 py-0.5 text-[10px] leading-none tabular-nums",
                  tab.highlight
                    ? "bg-warning/20 text-warning font-semibold"
                    : "bg-muted text-muted-foreground",
                )}
              >
                {tab.count}
              </span>
            </button>
          );
        })}
      </div>

      {notice && (
        <div
          role="status"
          className="flex items-center justify-between gap-2 rounded-md border border-primary/30 bg-primary/10 px-3 py-2 text-xs text-foreground"
        >
          <span>{notice}</span>
          <button
            type="button"
            onClick={() => setNotice(null)}
            aria-label={tx("关闭通知", "Dismiss notice")}
            className="shrink-0 rounded p-0.5 text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {error && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-md border border-destructive/35 bg-destructive/10 px-3 py-2 text-xs text-destructive"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span className="min-w-0 flex-1 break-words">{error}</span>
          <button
            type="button"
            onClick={() => setError(null)}
            aria-label={tx("关闭错误", "Dismiss error")}
            className="shrink-0 rounded p-0.5 hover:bg-destructive/15 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {unavailable ? (
        <div className="rounded-lg border border-border bg-card p-6 text-center text-sm text-muted-foreground space-y-2">
          <p>
            {tx(
              "当前服务端尚未启用统一工作项（Work Items）接口。",
              "Unified Work Items are not enabled on this server.",
            )}
          </p>
          <p className="text-xs">
            <a href="#gates" className="text-primary hover:underline">
              {tx("前往待确认门禁 →", "Open User Gates →")}
            </a>
          </p>
        </div>
      ) : loading && items.length === 0 ? (
        <div role="status" className="flex items-center justify-center gap-2 py-12 text-xs text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
          <span>{tx("正在加载工作项…", "Loading work items…")}</span>
        </div>
      ) : items.length === 0 ? (
        <div className="rounded-lg border border-dashed border-border bg-muted/20 p-8 text-center text-xs text-muted-foreground">
          {tx("当前没有活跃的工作项。", "No active work items right now.")}
        </div>
      ) : (
        <div className="space-y-6">
          {showNeedsYou && (
            <section aria-label={tx("等你拍板", "Needs you")} className="space-y-2.5">
              <h2 className="inline-flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-warning">
                <BellRing className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{tx("等你拍板", "Needs you")}</span>
                <span className="tabular-nums">({groups.needsYou.length})</span>
              </h2>
              {groups.needsYou.length === 0 ? (
                <p className="text-xs text-muted-foreground">
                  {tx("暂无需要你决策的事项。", "Nothing waiting for your decision.")}
                </p>
              ) : (
                <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
                  {groups.needsYou.map((item) => (
                    <div
                      key={`${item.item_id}-${item.version}`}
                      data-focused={focusedItemId === item.item_id ? "true" : undefined}
                      className={cn(
                        focusedItemId === item.item_id && "rounded-lg ring-2 ring-primary",
                      )}
                    >
                      <NeedsYouCard
                        item={item}
                        onAnswered={handleAnswered}
                        onReload={() => void loadItems()}
                      />
                    </div>
                  ))}
                </div>
              )}
            </section>
          )}

          {showOpenRest && groups.inProgress.length > 0 && (
            <section aria-label={tx("进行中", "In progress")} className="space-y-2">
              <h2 className="inline-flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-primary">
                <PlayCircle className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{tx("进行中", "In progress")}</span>
                <span className="tabular-nums">({groups.inProgress.length})</span>
              </h2>
              <ul className="space-y-2">
                {groups.inProgress.map((item) => (
                  <WorkItemRow
                    key={item.item_id}
                    item={item}
                    focused={focusedItemId === item.item_id}
                    busy={busyId === item.item_id}
                    onDone={() => void handleStatusAction(item, "done")}
                    onCancel={() => void handleStatusAction(item, "cancel")}
                  />
                ))}
              </ul>
            </section>
          )}

          {showOpenRest && groups.waiting.length > 0 && (
            <section aria-label={tx("等待唤醒", "Waiting")} className="space-y-2">
              <h2 className="inline-flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                <Clock className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{tx("等待唤醒", "Waiting")}</span>
                <span className="tabular-nums">({groups.waiting.length})</span>
              </h2>
              <ul className="space-y-2">
                {groups.waiting.map((item) => (
                  <WorkItemRow
                    key={item.item_id}
                    item={item}
                    focused={focusedItemId === item.item_id}
                    busy={busyId === item.item_id}
                    subtitle={
                      [
                        wakeSourceLabel(item.wake_source_kind, tx),
                        formatCountdown(item.wake_at, tx),
                        item.wake_reason,
                      ]
                        .filter(Boolean)
                        .join(" · ")
                    }
                    onDone={() => void handleStatusAction(item, "done")}
                    onCancel={() => void handleStatusAction(item, "cancel")}
                  />
                ))}
              </ul>
            </section>
          )}

          {showOpenRest && groups.planned.length > 0 && (
            <section aria-label={tx("计划中", "Planned")} className="space-y-2">
              <h2 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                {tx("计划中", "Planned")} ({groups.planned.length})
              </h2>
              <ul className="space-y-2">
                {groups.planned.map((item) => (
                  <WorkItemRow
                    key={item.item_id}
                    item={item}
                    focused={focusedItemId === item.item_id}
                    busy={busyId === item.item_id}
                    onDone={() => void handleStatusAction(item, "done")}
                    onCancel={() => void handleStatusAction(item, "cancel")}
                  />
                ))}
              </ul>
            </section>
          )}

          {showDone && (
            <section aria-label={tx("已完成", "Done")} className="space-y-2 border-t border-border/70 pt-4">
              <button
                type="button"
                onClick={() => setDoneExpanded((prev) => !prev)}
                aria-expanded={isDoneExpanded}
                className="inline-flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                {isDoneExpanded ? (
                  <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
                )}
                <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{tx("已完成 / 已取消", "Done / Cancelled")} ({groups.done.length})</span>
              </button>
              {isDoneExpanded && (
                groups.done.length === 0 ? (
                  <p className="text-xs text-muted-foreground">
                    {tx("暂无已完结的工作项。", "No completed or cancelled items.")}
                  </p>
                ) : (
                  <ul className="space-y-1.5">
                    {groups.done.map((item) => (
                      <li
                        key={item.item_id}
                        data-focused={focusedItemId === item.item_id ? "true" : undefined}
                        className={cn(
                          "rounded-md border border-border/60 bg-muted/20 px-3 py-2 text-xs text-muted-foreground",
                          focusedItemId === item.item_id && "ring-2 ring-primary",
                        )}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="min-w-0 flex-1 truncate line-through">{item.title}</span>
                          <Badge variant="outline" className="shrink-0 text-[10px]">
                            {item.status === "cancelled" ? tx("已取消", "Cancelled") : tx("已完成", "Done")}
                          </Badge>
                        </div>
                      </li>
                    ))}
                  </ul>
                )
              )}
            </section>
          )}
        </div>
      )}
    </div>
  );
}

function WorkItemRow({
  item,
  focused,
  busy,
  subtitle,
  onDone,
  onCancel,
}: {
  item: WorkItem;
  focused: boolean;
  busy: boolean;
  subtitle?: string;
  onDone: () => void;
  onCancel: () => void;
}) {
  const { tx } = useWorkLocale();
  return (
    <li
      data-work-item-row={item.item_id}
      data-focused={focused ? "true" : undefined}
      className={cn(
        "flex items-start justify-between gap-3 rounded-lg border border-border bg-card px-3.5 py-2.5 text-xs",
        focused && "ring-2 ring-primary",
      )}
    >
      <div className="min-w-0 flex-1">
        <p className="break-words font-medium text-foreground">{item.title}</p>
        {subtitle ? (
          <p className="mt-0.5 break-words text-[11px] text-muted-foreground">{subtitle}</p>
        ) : item.summary ? (
          <p className="mt-0.5 line-clamp-2 break-words text-[11px] text-muted-foreground">{item.summary}</p>
        ) : null}
      </div>
      <div className="flex shrink-0 items-center gap-1">
        <button
          type="button"
          disabled={busy}
          onClick={onDone}
          aria-label={tx(`标记完成：${item.title}`, `Mark done: ${item.title}`)}
          title={tx("标记完成", "Mark done")}
          className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-45 pointer-coarse:h-11 pointer-coarse:w-11"
        >
          <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={onCancel}
          aria-label={tx(`取消事项：${item.title}`, `Cancel: ${item.title}`)}
          title={tx("取消", "Cancel")}
          className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-destructive/15 hover:text-destructive focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-45 pointer-coarse:h-11 pointer-coarse:w-11"
        >
          <XCircle className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      </div>
    </li>
  );
}
