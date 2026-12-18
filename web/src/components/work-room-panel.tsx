import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Bell,
  Circle,
  CircleDashed,
  CircleDot,
  CircleSlash,
  CornerDownRight,
  FileCode,
  GitCommitHorizontal,
  Hourglass,
  Info,
  Loader2,
  type LucideIcon,
  Megaphone,
  MessageCircleQuestionMark,
  MessagesSquare,
  Plug,
  RefreshCw,
  Send,
  TriangleAlert,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  fetchTaskRoom,
  isActiveTask,
  postTaskRoomMessage,
  type RoomMessage,
  type RoomMessageKind,
  type RoomPresence,
  type RoomView,
  type TaskDetail,
} from "@/lib/api";
import { realtimeHub, type RealtimeHub } from "@/lib/realtime-hub";
import {
  PRESENCE_LABELS,
  ROOM_KIND_LABELS,
  appendPushedRoomMessage,
  audienceText,
  extractPushedRoomMessage,
  filterMessages,
  mergeRoom,
  type RoomFilter,
} from "@/lib/room";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const ROOM_FALLBACK_POLL_MS = 10_000;

const PRESENCE_UI: Record<RoomPresence, { icon: LucideIcon; tone: string }> = {
  online: { icon: CircleDot, tone: "text-success" },
  waiting: { icon: Hourglass, tone: "text-warning" },
  offline: { icon: Circle, tone: "text-muted-foreground" },
  planned: { icon: CircleDashed, tone: "text-muted-foreground" },
  dropped: { icon: CircleSlash, tone: "text-muted-foreground" },
  consulting: { icon: Loader2, tone: "text-primary" },
};

const KIND_ICON: Record<RoomMessageKind, LucideIcon> = {
  info: Info,
  question: MessageCircleQuestionMark,
  answer: CornerDownRight,
  interface: Plug,
  announce: Megaphone,
  notice: Bell,
  escalation: TriangleAlert,
};

const FILTERS: { id: RoomFilter; label: string }[] = [
  { id: "all", label: "全部" },
  { id: "interface", label: "接口" },
  { id: "unanswered", label: "待回答" },
];

function formatClock(iso?: string): string {
  if (!iso) return "";
  const parsed = new Date(iso);
  return Number.isNaN(parsed.getTime()) ? iso : parsed.toLocaleTimeString([], { hour12: false });
}

interface TopologyPill {
  id: string;
  target: string;
  label: string;
  kind: "planner" | "work" | "review";
  presence: RoomPresence;
}

export function WorkRoomPanel({
  taskId,
  task,
  hub = realtimeHub,
}: {
  taskId: string;
  task: Pick<TaskDetail, "status"> & Partial<Pick<TaskDetail, "group" | "roles">>;
  hub?: RealtimeHub;
}) {
  const active = task.group
    ? isActiveTask({ group: task.group })
    : !["completed", "failed", "cancelled", "stopped"].includes(task.status);
  const [view, setView] = useState<RoomView | null>(null);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState<RoomFilter>("all");
  const [target, setTarget] = useState("all");
  const [kind, setKind] = useState<"announce" | "info" | "question">("announce");
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState("");
  const [refreshTick, setRefreshTick] = useState(0);
  const lastIdRef = useRef(0);

  const loadRoom = useCallback(async (signal?: AbortSignal, full = false) => {
    const after = full ? 0 : lastIdRef.current;
    let next = await fetchTaskRoom(taskId, { ...(after > 0 ? { after } : {}), signal });
    const whole = !after || next.more;
    if (after > 0 && next.more) {
      next = await fetchTaskRoom(taskId, { signal });
    }
    const newest = next.messages.length ? next.messages[next.messages.length - 1].id : 0;
    lastIdRef.current = whole ? newest : Math.max(after, newest);
    setView((prev) => mergeRoom(prev, next, !whole));
    setError("");
  }, [taskId]);

  useEffect(() => {
    lastIdRef.current = 0;
    setView(null);
    setError("");
    setSendError("");
    let stopped = false;
    let busy = false;
    let debounceTimer: ReturnType<typeof setTimeout> | undefined;
    let fallbackTimer: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();

    const clearFallback = () => {
      if (fallbackTimer !== undefined) {
        clearTimeout(fallbackTimer);
        fallbackTimer = undefined;
      }
    };

    const run = async (signal?: AbortSignal) => {
      if (busy || stopped) return;
      busy = true;
      clearFallback();
      try {
        await loadRoom(signal ?? controller.signal);
      } catch (err) {
        if (!stopped && !(signal ?? controller.signal).aborted) setError(errorText(err));
      } finally {
        busy = false;
        if (!stopped && active && hub.getState() !== "open" && document.visibilityState !== "hidden") {
          scheduleFallback();
        }
      }
    };

    const scheduleDebounced = () => {
      if (stopped) return;
      if (debounceTimer !== undefined) clearTimeout(debounceTimer);
      debounceTimer = setTimeout(() => {
        debounceTimer = undefined;
        void run();
      }, 80);
    };

    const scheduleFallback = () => {
      clearFallback();
      if (stopped || !active || busy || hub.getState() === "open" || document.visibilityState === "hidden") return;
      fallbackTimer = setTimeout(() => {
        fallbackTimer = undefined;
        void run();
      }, ROOM_FALLBACK_POLL_MS);
    };

    if (!active) {
      void run();
      return () => {
        stopped = true;
        controller.abort();
      };
    }

    const unsubRoom = hub.subscribe(["room.message"], (_topic, data) => {
      if (stopped || data.task_id !== taskId) return;
      const pushed = extractPushedRoomMessage(data);
      if (pushed) {
        lastIdRef.current = Math.max(lastIdRef.current, pushed.id);
        setView((prev) => appendPushedRoomMessage(prev, pushed));
        return;
      }
      scheduleDebounced();
    });

    let sawDisconnect = hub.getState() === "disconnected";

    const unsubResync = hub.onResync(() => {
      if (!stopped) scheduleDebounced();
    });

    const unsubConn = hub.onConnectionChange((nextState, prevState) => {
      if (stopped) return;
      if (nextState === "open") {
        clearFallback();
        if (sawDisconnect || prevState === "disconnected") {
          sawDisconnect = false;
          scheduleDebounced();
        }
        return;
      }
      if (nextState === "disconnected") sawDisconnect = true;
      scheduleFallback();
    });

    const onVisibility = () => {
      if (document.visibilityState === "hidden") clearFallback();
      else if (hub.getState() !== "open") void run();
    };
    document.addEventListener("visibilitychange", onVisibility);

    void run();

    return () => {
      stopped = true;
      if (debounceTimer !== undefined) clearTimeout(debounceTimer);
      clearFallback();
      unsubRoom();
      unsubResync();
      unsubConn();
      document.removeEventListener("visibilitychange", onVisibility);
      controller.abort();
    };
  }, [taskId, active, refreshTick, loadRoom, hub]);

  const topologyPills = useMemo<TopologyPill[]>(() => {
    const pills: TopologyPill[] = [
      {
        id: "planner",
        target: "planner",
        label: "Planner",
        kind: "planner",
        presence: active ? "online" : "offline",
      },
    ];
    const seen = new Set<string>(["planner"]);
    for (const seat of view?.seats ?? []) {
      seen.add(seat.seat);
      seen.add(seat.role);
      pills.push({
        id: seat.seat,
        target: seat.seat,
        label: seat.seat,
        kind: seat.kind === "review" ? "review" : "work",
        presence: seat.presence,
      });
    }
    for (const customRole of task.roles ?? []) {
      if (seen.has(customRole.id)) continue;
      seen.add(customRole.id);
      pills.push({
        id: `role:${customRole.id}`,
        target: customRole.id,
        label: customRole.id,
        kind: customRole.kind === "review" ? "review" : "work",
        presence: "planned",
      });
    }
    return pills;
  }, [active, view?.seats, task.roles]);

  const directiveTargets = useMemo(() => {
    const options: { value: string; label: string }[] = [
      { value: "all", label: "@all（广播全体）" },
      { value: "planner", label: "@planner（规划者）" },
    ];
    const added = new Set<string>(["all", "planner"]);
    for (const seat of view?.seats ?? []) {
      if (!added.has(seat.role)) {
        added.add(seat.role);
        options.push({ value: seat.role, label: `@${seat.role}（角色）` });
      }
      if (!added.has(seat.seat)) {
        added.add(seat.seat);
        options.push({ value: seat.seat, label: `@${seat.seat}（席位）` });
      }
    }
    return options;
  }, [view?.seats]);

  useEffect(() => {
    if (!directiveTargets.some((opt) => opt.value === target)) {
      setTarget("all");
    }
  }, [directiveTargets, target]);

  const visibleMessages: RoomMessage[] = useMemo(() => {
    if (!view) return [];
    return filterMessages(view.messages, filter, "");
  }, [view, filter]);

  const roomEnabled = view?.enabled ?? true;
  const canSend = active && roomEnabled && !sending;

  const handleSend = async () => {
    const body = draft.trim();
    if (!body || !canSend) return;
    setSending(true);
    setSendError("");
    try {
      await postTaskRoomMessage(taskId, {
        to: [target],
        kind,
        body,
      });
      setDraft("");
      await loadRoom(undefined, false);
    } catch (err) {
      setSendError(errorText(err));
    } finally {
      setSending(false);
    }
  };

  return (
    <section
      aria-label="AgentRoom 协作室"
      className="flex min-h-0 min-w-0 flex-1 flex-col bg-background"
    >
      <div className="shrink-0 space-y-2.5 border-b border-border/80 bg-muted/20 px-4 py-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <MessagesSquare className="h-4 w-4 text-primary" aria-hidden="true" />
            <h2 className="text-sm font-semibold text-foreground">AgentRoom 实时协作室</h2>
            {view && (
              <span className="text-xs text-muted-foreground">
                {view.counts.messages} 条消息
                {view.counts.unanswered > 0 ? ` · ${view.counts.unanswered} 待回答` : ""}
              </span>
            )}
          </div>
          <div className="flex items-center gap-1.5">
            <div role="tablist" aria-label="协作室消息筛选" className="inline-flex rounded-md border border-border/80 bg-background p-0.5">
              {FILTERS.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  role="tab"
                  aria-selected={filter === item.id}
                  onClick={() => setFilter(item.id)}
                  className={cn(
                    "rounded px-2 py-0.5 text-xs font-medium transition-colors",
                    filter === item.id
                      ? "bg-primary/15 text-primary"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  {item.label}
                </button>
              ))}
            </div>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              aria-label="刷新协作室"
              onClick={() => setRefreshTick((n) => n + 1)}
              className="h-7 w-7 p-0 text-muted-foreground hover:text-foreground"
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            </Button>
          </div>
        </div>

        <div aria-label="活跃角色拓扑" className="flex flex-wrap items-center gap-1.5">
          {topologyPills.map((pill) => {
            const { icon: Icon, tone } = PRESENCE_UI[pill.presence] ?? PRESENCE_UI.offline;
            const selectable = directiveTargets.some((opt) => opt.value === pill.target);
            const selected = target === pill.target;
            return (
              <button
                key={pill.id}
                type="button"
                disabled={!selectable}
                onClick={() => { if (selectable) setTarget(pill.target); }}
                title={`${pill.label} · ${PRESENCE_LABELS[pill.presence] ?? pill.presence}`}
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs transition-colors",
                  selected
                    ? "border-primary/60 bg-primary/12 text-primary"
                    : "border-border/80 bg-background text-foreground hover:bg-accent/60",
                  !selectable && "cursor-default opacity-80 hover:bg-background",
                )}
              >
                <Icon className={cn("h-3 w-3 shrink-0", tone)} aria-hidden="true" />
                <span className="font-mono text-[11px]">{pill.label}</span>
                <span className="text-[10px] text-muted-foreground">
                  {pill.kind === "planner" ? "编排" : pill.kind === "review" ? "评审" : "执行"}
                </span>
              </button>
            );
          })}
        </div>
      </div>

      <div className="min-h-0 flex-1 space-y-2.5 overflow-y-auto px-4 py-3">
        {error && (
          <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
            协作室加载失败：{error}
          </div>
        )}

        {!view && !error ? (
          <p role="status" className="text-xs text-muted-foreground">
            正在加载协作室消息…
          </p>
        ) : !roomEnabled ? (
          <p className="rounded-md border border-border/80 bg-muted/30 px-3 py-2 text-xs text-muted-foreground">
            当前项目已关闭 AgentRoom，可在项目设置中重新开启。
          </p>
        ) : visibleMessages.length === 0 ? (
          <div className="rounded-lg border border-dashed border-border/80 px-4 py-6 text-center text-xs text-muted-foreground">
            暂无协作室消息。你可以直接在下方选择 @角色 发送指令或向全体成员广播。
          </div>
        ) : (
          visibleMessages.map((msg) => {
            const Icon = KIND_ICON[msg.kind] ?? Info;
            const isOperator = msg.from === "operator";
            return (
              <article
                key={msg.id}
                className={cn(
                  "space-y-1.5 rounded-lg border p-3 text-xs",
                  isOperator
                    ? "border-primary/40 bg-primary/5"
                    : msg.kind === "escalation"
                      ? "border-warning/50 bg-warning/5"
                      : "border-border/80 bg-card",
                )}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-mono font-semibold text-foreground">{msg.from}</span>
                    <span className="text-muted-foreground">→</span>
                    <span className="font-mono text-muted-foreground">{audienceText(msg.to)}</span>
                    <Badge variant={msg.kind === "interface" ? "default" : msg.kind === "escalation" ? "warning" : "outline"} className="gap-1 px-1.5 py-0 text-[10px]">
                      <Icon className="h-2.5 w-2.5" aria-hidden="true" />
                      {ROOM_KIND_LABELS[msg.kind] ?? msg.kind}
                    </Badge>
                    {msg.reply_to && (
                      <span className="text-[11px] text-muted-foreground">回复 #{msg.reply_to}</span>
                    )}
                  </div>
                  <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
                    <span>#{msg.id}</span>
                    {msg.at && <span>{formatClock(msg.at)}</span>}
                  </div>
                </div>
                <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground">
                  {msg.body}
                </p>
                {((msg.files && msg.files.length > 0) || (msg.commits && msg.commits.length > 0)) && (
                  <div className="flex flex-wrap items-center gap-1.5 pt-1">
                    {msg.files?.map((file) => (
                      <span key={file} className="inline-flex items-center gap-1 rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground">
                        <FileCode className="h-3 w-3" aria-hidden="true" />
                        {file}
                      </span>
                    ))}
                    {msg.commits?.map((commit) => (
                      <span key={commit} className="inline-flex items-center gap-1 rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground">
                        <GitCommitHorizontal className="h-3 w-3" aria-hidden="true" />
                        {commit.slice(0, 8)}
                      </span>
                    ))}
                  </div>
                )}
              </article>
            );
          })
        )}
      </div>

      <div className="shrink-0 space-y-2 border-t border-border bg-muted/15 px-4 py-3">
        {sendError && (
          <p role="alert" className="text-xs text-destructive">
            发送失败：{sendError}
          </p>
        )}
        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="指令目标角色"
            value={target}
            disabled={!canSend}
            onChange={(event) => setTarget(event.target.value)}
            className="h-8 rounded-md border border-input bg-background px-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50"
          >
            {directiveTargets.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
          <select
            aria-label="指令类型"
            value={kind}
            disabled={!canSend}
            onChange={(event) => setKind(event.target.value as "announce" | "info" | "question")}
            className="h-8 rounded-md border border-input bg-background px-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50"
          >
            <option value="announce">公告指令 (announce)</option>
            <option value="info">信息同步 (info)</option>
            <option value="question">提问 (question)</option>
          </select>
          {!active && (
            <span className="text-xs text-muted-foreground">任务已结束，协作室只读</span>
          )}
        </div>
        <div className="flex items-end gap-2">
          <textarea
            aria-label="协作室指令内容"
            rows={2}
            disabled={!canSend}
            placeholder={
              !active
                ? "任务已结束，无法继续发送指令"
                : !roomEnabled
                  ? "当前项目未开启协作室"
                  : `向 ${target === "all" ? "全体成员" : `@${target}`} 发送实时协作指令（⌘/Ctrl + Enter 发送）…`
            }
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
                event.preventDefault();
                void handleSend();
              }
            }}
            className="min-h-[2.75rem] flex-1 resize-none rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50 pointer-coarse:text-base"
          />
          <Button
            type="button"
            disabled={!canSend || !draft.trim()}
            onClick={() => void handleSend()}
            className="h-10 shrink-0 gap-1.5"
          >
            <Send className="h-3.5 w-3.5" aria-hidden="true" />
            {sending ? "发送中…" : "发送指令"}
          </Button>
        </div>
      </div>
    </section>
  );
}
