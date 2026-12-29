import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  BellRing,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Link2,
  ListChecks,
  Loader2,
  Mail,
  MessagesSquare,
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
  getWorkItem,
  isFeatureUnavailableError,
  isVersionConflictError,
  listWorkItems,
  type WorkItem,
  type WorkItemEvent,
  type WorkItemLink,
} from "@/lib/api-work-items";
import { useWorkLocale } from "@/lib/i18n";
import { useRealtimeTopic } from "@/lib/polling";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const WORK_ITEM_TOPICS = ["work_item.updated", "work_item.needs_you"] as const;

export interface WorkItemsDrawerProps {
  open: boolean;
  onClose: () => void;
  managerId?: string | null;
  projectId?: string | null;
  onOpenBotMail?: (threadId: string, workItemId?: string) => void;
  onOpenBotRoom?: (roomId: string, workItemId?: string) => void;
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

/**
 * Lazy-loaded unified Work Items drawer.
 * Zero startup requests: fetches `/api/v1/work_items/list` and subscribes to SSE ONLY while `open` is true.
 * Groups items in strict priority order: Needs you -> In progress -> Waiting -> Planned -> Done.
 */
export function WorkItemsDrawer({
  open,
  onClose,
  managerId = null,
  projectId = null,
  onOpenBotMail,
  onOpenBotRoom,
}: WorkItemsDrawerProps) {
  const { tx } = useWorkLocale();
  const [items, setItems] = useState<WorkItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [doneExpanded, setDoneExpanded] = useState(false);
  const drawerRef = useRef<HTMLElement>(null);

  const loadItems = useCallback(
    async (signal?: AbortSignal) => {
      if (!open) return;
      setLoading(true);
      setError(null);
      try {
        const res = await listWorkItems(
          {
            limit: 100,
            ...(managerId ? { manager_id: managerId } : {}),
            ...(projectId ? { project_id: projectId } : {}),
          },
          signal,
        );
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
    },
    [open, managerId, projectId],
  );

  useRealtimeTopic(WORK_ITEM_TOPICS, (signal) => loadItems(signal), {
    enabled: open,
    fallbackPollMs: 30_000,
    deps: [open, managerId, projectId],
  });

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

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

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-background/60 backdrop-blur-[1px]" onClick={onClose}>
      <aside
        ref={drawerRef}
        role="dialog"
        aria-modal="true"
        aria-label={tx("工作事项", "Work Items")}
        data-work-items-drawer=""
        onClick={(event) => event.stopPropagation()}
        className="flex h-dvh w-[min(32rem,calc(100vw-1.5rem))] flex-col border-l border-border bg-background shadow-lg"
      >
        <header className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-3">
          <div className="flex min-w-0 items-center gap-2">
            <ListChecks className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
            <h2 className="truncate text-sm font-semibold text-foreground">{tx("工作事项", "Work Items")}</h2>
            {groups.needsYou.length > 0 && (
              <Badge variant="outline" className="border-warning/40 bg-warning/15 text-[11px] font-semibold text-warning tabular-nums">
                {tx(`${groups.needsYou.length} 待你拍板`, `${groups.needsYou.length} needs you`)}
              </Badge>
            )}
          </div>
          <div className="flex shrink-0 items-center gap-1">
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={loading}
              onClick={() => void loadItems()}
              aria-label={tx("刷新工作事项", "Refresh work items")}
              className="h-7 w-7 p-0 pointer-coarse:h-11 pointer-coarse:w-11"
            >
              <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} aria-hidden="true" />
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={onClose}
              aria-label={tx("关闭工作事项抽屉", "Close Work Items drawer")}
              className="h-7 w-7 p-0 pointer-coarse:h-11 pointer-coarse:w-11"
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </Button>
          </div>
        </header>

        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-4">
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
            <div className="rounded-lg border border-border bg-muted/25 p-4 text-center text-xs text-muted-foreground">
              {tx(
                "当前服务端尚未启用统一工作事项（Work Items）接口。",
                "Unified Work Items are not enabled on this server.",
              )}
            </div>
          ) : loading && items.length === 0 ? (
            <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
              {tx("正在加载工作事项…", "Loading work items…")}
            </div>
          ) : items.length === 0 ? (
            <div className="rounded-lg border border-border bg-muted/25 p-6 text-center text-xs text-muted-foreground">
              {tx("当前没有活跃的工作事项。", "No active work items right now.")}
            </div>
          ) : (
            <>
              {/* 1. Needs you */}
              <section aria-label={tx("等你拍板", "Needs you")} className="space-y-2">
                <div className="flex items-center justify-between">
                  <h3 className="inline-flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-warning">
                    <BellRing className="h-3.5 w-3.5" aria-hidden="true" />
                    {tx("等你拍板", "Needs you")}
                    <span className="tabular-nums">({groups.needsYou.length})</span>
                  </h3>
                </div>
                {groups.needsYou.length === 0 ? (
                  <p className="text-xs text-muted-foreground">
                    {tx("暂无需要你决策的事项。", "Nothing waiting for your decision.")}
                  </p>
                ) : (
                  <div className="space-y-2.5">
                    {groups.needsYou.map((item) => (
                      <div key={`${item.item_id}-${item.version}`} className="space-y-1">
                        <NeedsYouCard
                          item={item}
                          onAnswered={handleAnswered}
                          onReload={() => void loadItems()}
                        />
                        <WorkItemCollabLinks
                          item={item}
                          onOpenBotMail={onOpenBotMail}
                          onOpenBotRoom={onOpenBotRoom}
                        />
                      </div>
                    ))}
                  </div>
                )}
              </section>

              {/* 2. In progress */}
              {groups.inProgress.length > 0 && (
                <section aria-label={tx("进行中", "In progress")} className="space-y-2">
                  <h3 className="inline-flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-primary">
                    <PlayCircle className="h-3.5 w-3.5" aria-hidden="true" />
                    {tx("进行中", "In progress")}
                    <span className="tabular-nums">({groups.inProgress.length})</span>
                  </h3>
                  <ul className="space-y-1.5">
                    {groups.inProgress.map((item) => (
                      <WorkItemCompactRow
                        key={item.item_id}
                        item={item}
                        busy={busyId === item.item_id}
                        onDone={() => void handleStatusAction(item, "done")}
                        onCancel={() => void handleStatusAction(item, "cancel")}
                        onOpenBotMail={onOpenBotMail}
                        onOpenBotRoom={onOpenBotRoom}
                      />
                    ))}
                  </ul>
                </section>
              )}

              {/* 3. Waiting */}
              {groups.waiting.length > 0 && (
                <section aria-label={tx("等待中", "Waiting")} className="space-y-2">
                  <h3 className="inline-flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                    <Clock className="h-3.5 w-3.5" aria-hidden="true" />
                    {tx("等待唤醒", "Waiting")}
                    <span className="tabular-nums">({groups.waiting.length})</span>
                  </h3>
                  <ul className="space-y-1.5">
                    {groups.waiting.map((item) => (
                      <WorkItemCompactRow
                        key={item.item_id}
                        item={item}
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
                        onOpenBotMail={onOpenBotMail}
                        onOpenBotRoom={onOpenBotRoom}
                      />
                    ))}
                  </ul>
                </section>
              )}

              {/* 4. Planned */}
              {groups.planned.length > 0 && (
                <section aria-label={tx("计划中", "Planned")} className="space-y-2">
                  <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                    {tx("计划中", "Planned")} ({groups.planned.length})
                  </h3>
                  <ul className="space-y-1.5">
                    {groups.planned.map((item) => (
                      <WorkItemCompactRow
                        key={item.item_id}
                        item={item}
                        busy={busyId === item.item_id}
                        onDone={() => void handleStatusAction(item, "done")}
                        onCancel={() => void handleStatusAction(item, "cancel")}
                        onOpenBotMail={onOpenBotMail}
                        onOpenBotRoom={onOpenBotRoom}
                      />
                    ))}
                  </ul>
                </section>
              )}

              {/* 5. Done / Closed (collapsed by default) */}
              {groups.done.length > 0 && (
                <section aria-label={tx("已完成", "Done")} className="space-y-2 border-t border-border/70 pt-3">
                  <button
                    type="button"
                    onClick={() => setDoneExpanded((prev) => !prev)}
                    aria-expanded={doneExpanded}
                    className="inline-flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                  >
                    {doneExpanded ? (
                      <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
                    ) : (
                      <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
                    )}
                    <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                    {tx("已完成 / 已取消", "Done / Cancelled")} ({groups.done.length})
                  </button>
                  {doneExpanded && (
                    <ul className="space-y-1.5">
                      {groups.done.map((item) => (
                        <li
                          key={item.item_id}
                          className="rounded-md border border-border/60 bg-muted/20 px-3 py-2 text-xs text-muted-foreground"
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
                  )}
                </section>
              )}
            </>
          )}
        </div>
      </aside>
    </div>
  );
}

function WorkItemCompactRow({
  item,
  busy,
  subtitle,
  onDone,
  onCancel,
  onOpenBotMail,
  onOpenBotRoom,
}: {
  item: WorkItem;
  busy: boolean;
  subtitle?: string;
  onDone: () => void;
  onCancel: () => void;
  onOpenBotMail?: (threadId: string, workItemId?: string) => void;
  onOpenBotRoom?: (roomId: string, workItemId?: string) => void;
}) {
  const { tx } = useWorkLocale();
  return (
    <li
      data-work-item-row={item.item_id}
      className="rounded-md border border-border bg-card px-3 py-2 text-xs"
    >
      <div className="flex items-start justify-between gap-2">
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
      </div>
      <WorkItemCollabLinks
        item={item}
        onOpenBotMail={onOpenBotMail}
        onOpenBotRoom={onOpenBotRoom}
      />
    </li>
  );
}

function WorkItemCollabLinks({
  item,
  onOpenBotMail,
  onOpenBotRoom,
}: {
  item: WorkItem;
  onOpenBotMail?: (threadId: string, workItemId?: string) => void;
  onOpenBotRoom?: (roomId: string, workItemId?: string) => void;
}) {
  const { tx } = useWorkLocale();
  const [expanded, setExpanded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [links, setLinks] = useState<WorkItemLink[] | null>(null);
  const [events, setEvents] = useState<WorkItemEvent[] | null>(null);

  const directMailRef =
    item.source_kind === "bot_mail_thread" && item.source_ref ? item.source_ref : null;
  const directRoomRef =
    item.source_kind === "bot_group_room" && item.source_ref ? item.source_ref : null;

  const toggleExpand = async () => {
    const next = !expanded;
    setExpanded(next);
    if (next && links === null && !loading) {
      setLoading(true);
      try {
        const res = await getWorkItem(item.item_id, { include_links: true, include_events: true });
        setLinks(res.links ?? []);
        setEvents(res.events ?? []);
      } catch {
        setLinks([]);
        setEvents([]);
      } finally {
        setLoading(false);
      }
    }
  };

  const collabLinks = useMemo(
    () => (links ?? []).filter((l) => l.target_kind === "bot_mail_thread" || l.target_kind === "bot_group_room"),
    [links],
  );

  const collabEvents = useMemo(
    () =>
      (events ?? []).filter(
        (ev) =>
          typeof ev.payload?.thread_id === "string"
          || typeof ev.payload?.handoff_to === "string"
          || typeof ev.payload?.room_id === "string",
      ),
    [events],
  );

  if (!onOpenBotMail && !onOpenBotRoom && !directMailRef && !directRoomRef) return null;

  return (
    <div className="mt-1.5 space-y-1.5 border-t border-border/50 pt-1.5">
      <div className="flex flex-wrap items-center gap-1.5">
        {directMailRef && (
          <button
            type="button"
            onClick={() => onOpenBotMail?.(directMailRef, item.item_id)}
            data-work-item-bot-mail={directMailRef}
            className="inline-flex items-center gap-1 rounded border border-primary/35 bg-primary/10 px-1.5 py-0.5 font-mono text-[10px] text-primary hover:bg-primary/20 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <Mail className="h-2.5 w-2.5" aria-hidden="true" />
            {directMailRef}
          </button>
        )}
        {directRoomRef && (
          <button
            type="button"
            onClick={() => onOpenBotRoom?.(directRoomRef, item.item_id)}
            data-work-item-bot-room={directRoomRef}
            className="inline-flex items-center gap-1 rounded border border-primary/35 bg-primary/10 px-1.5 py-0.5 font-mono text-[10px] text-primary hover:bg-primary/20 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <MessagesSquare className="h-2.5 w-2.5" aria-hidden="true" />
            {directRoomRef}
          </button>
        )}
        <button
          type="button"
          onClick={() => void toggleExpand()}
          aria-expanded={expanded}
          data-work-item-collab-toggle={item.item_id}
          className="inline-flex items-center gap-1 rounded px-1 py-0.5 text-[10px] text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          <Link2 className="h-2.5 w-2.5" aria-hidden="true" />
          {expanded ? tx("收起协作关联", "Hide collaboration") : tx("协作关联", "Collaboration")}
        </button>
      </div>

      {expanded && (
        <div data-work-item-collab-details={item.item_id} className="space-y-1.5 pl-1 text-[11px]">
          {loading ? (
            <span className="inline-flex items-center gap-1 text-muted-foreground">
              <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
              {tx("加载关联…", "Loading links…")}
            </span>
          ) : collabLinks.length === 0 && collabEvents.length === 0 ? (
            <p className="text-muted-foreground">
              {tx("暂无关联的 Bot 邮件或协作群。", "No linked Bot Mail threads or Group Rooms.")}
            </p>
          ) : (
            <>
              {collabLinks.length > 0 && (
                <div className="flex flex-wrap items-center gap-1.5">
                  {collabLinks.map((link) => {
                    const isMail = link.target_kind === "bot_mail_thread";
                    return (
                      <button
                        key={link.link_id}
                        type="button"
                        onClick={() =>
                          isMail
                            ? onOpenBotMail?.(link.target_ref, item.item_id)
                            : onOpenBotRoom?.(link.target_ref, item.item_id)
                        }
                        data-work-item-link-kind={link.target_kind}
                        data-work-item-link-ref={link.target_ref}
                        className="inline-flex items-center gap-1 rounded border border-primary/35 bg-primary/10 px-1.5 py-0.5 font-mono text-[10px] text-primary hover:bg-primary/20 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                      >
                        {isMail ? (
                          <Mail className="h-2.5 w-2.5" aria-hidden="true" />
                        ) : (
                          <MessagesSquare className="h-2.5 w-2.5" aria-hidden="true" />
                        )}
                        <span>{link.target_ref}</span>
                        {link.relation && (
                          <span className="text-[9px] opacity-75">({link.relation})</span>
                        )}
                      </button>
                    );
                  })}
                </div>
              )}
              {collabEvents.length > 0 && (
                <ul className="space-y-1 text-[10px] text-muted-foreground">
                  {collabEvents.slice(-3).map((ev) => {
                    const handoffFrom = typeof ev.payload?.handoff_from === "string" ? ev.payload.handoff_from : null;
                    const handoffTo = typeof ev.payload?.handoff_to === "string" ? ev.payload.handoff_to : null;
                    const threadId = typeof ev.payload?.thread_id === "string" ? ev.payload.thread_id : null;
                    return (
                      <li key={ev.event_id} className="flex flex-wrap items-center gap-1">
                        {handoffFrom && handoffTo ? (
                          <span>
                            {tx(`交接：${handoffFrom} → ${handoffTo}`, `Handoff: ${handoffFrom} → ${handoffTo}`)}
                          </span>
                        ) : (
                          <span>{ev.event_type}</span>
                        )}
                        {threadId && (
                          <button
                            type="button"
                            onClick={() => onOpenBotMail?.(threadId, item.item_id)}
                            className="font-mono text-primary underline-offset-2 hover:underline"
                          >
                            {threadId}
                          </button>
                        )}
                      </li>
                    );
                  })}
                </ul>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}
