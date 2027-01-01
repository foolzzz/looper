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
  ShieldAlert,
  TriangleAlert,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  fetchTaskRoom,
  isActiveTask,
  postTaskRoomMessage,
  type RoomDeliveryState,
  type RoomMessage,
  type RoomMessageKind,
  type RoomPresence,
  type RoomResolvedBy,
  type RoomView,
  type TaskDetail,
} from "@/lib/api";
import { useWorkLocale, type Locale } from "@/lib/i18n";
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

function formatClock(iso?: string): string {
  if (!iso) return "";
  const parsed = new Date(iso);
  return Number.isNaN(parsed.getTime()) ? iso : parsed.toLocaleTimeString([], { hour12: false });
}

function localizedPresence(presence: RoomPresence, locale: Locale): string {
  if (locale === "en") return PRESENCE_LABELS[presence] ?? presence;
  switch (presence) {
    case "online":
      return "在线";
    case "waiting":
      return "等待中";
    case "offline":
      return "离线";
    case "planned":
      return "未启动";
    case "dropped":
      return "已跳过";
    case "consulting":
      return "咨询中";
    default:
      return PRESENCE_LABELS[presence] ?? presence;
  }
}

const EXPLICIT_NON_ALL_MENTION_RE = /(?:^|[\s(（【\[,，;；])@([A-Za-z0-9][A-Za-z0-9._@-]{0,79})/g;

function hasSpecificMentionInBody(body: string): boolean {
  EXPLICIT_NON_ALL_MENTION_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = EXPLICIT_NON_ALL_MENTION_RE.exec(body)) !== null) {
    if (match[1].toLowerCase() !== "all") return true;
  }
  return false;
}
interface TopologyPill {
  id: string;
  target: string;
  label: string;
  kind: "planner" | "work" | "review";
  presence: RoomPresence;
}

export interface RoomMentionCandidate {
  id: string;
  token: string;
  label: string;
  description: string;
  kind: "coordinator" | "work" | "review" | "broadcast";
  presence?: RoomPresence;
}

interface MentionTrigger {
  start: number;
  end: number;
  query: string;
}

export function findRoomMentionTrigger(draft: string, caret: number): MentionTrigger | null {
  const before = draft.slice(0, caret);
  const match = /(?:^|[\s(（【\[,，;；])@([A-Za-z0-9._@-]*)$/.exec(before);
  if (!match) return null;
  const query = match[1];
  const start = before.length - query.length - 1;
  return { start, end: caret, query };
}

function deliveryStateBadge(
  state: RoomDeliveryState | undefined,
  locale: Locale,
): { label: string; variant: "default" | "secondary" | "success" | "warning" | "destructive" | "outline" } | null {
  if (!state || state === "pending") return null;
  const en = locale === "en";
  switch (state) {
    case "steered":
      return { label: en ? "steered" : "已追改 steered", variant: "success" };
    case "woken":
      return { label: en ? "woken" : "已唤醒 woken", variant: "success" };
    case "resumed":
      return { label: en ? "resumed" : "已恢复 resumed", variant: "default" };
    case "queued":
      return { label: en ? "queued" : "已排队 queued", variant: "secondary" };
    case "circuit_broken":
      return { label: en ? "3-round circuit-break" : "3 轮熔断", variant: "destructive" };
    case "suppressed":
      return { label: en ? "suppressed" : "静默入箱 suppressed", variant: "outline" };
    case "ignored":
      return { label: en ? "ignored" : "未送达 ignored", variant: "warning" };
    default:
      return null;
  }
}

function resolvedByLabel(resolvedBy: RoomResolvedBy | undefined, locale: Locale): string | null {
  if (!resolvedBy) return null;
  const en = locale === "en";
  switch (resolvedBy) {
    case "peer":
      return en ? "Resolved by peer" : "同伴闭环";
    case "coordinator":
      return en ? "Resolved by coordinator" : "协调者裁决";
    case "operator":
      return en ? "Resolved by operator" : "人工裁决";
    case "timed_out":
      return en ? "Timed out" : "超时未闭环";
    default:
      return null;
  }
}

export function WorkRoomPanel({
  taskId,
  task,
  hub = realtimeHub,
}: {
  taskId: string;
  task: Pick<TaskDetail, "status"> & Partial<Pick<TaskDetail, "group" | "roles" | "coordinator_mode">>;
  hub?: RealtimeHub;
}) {
  const { locale, tx } = useWorkLocale();
  const isEmployeeMode = task.coordinator_mode === "employee";
  const active = task.group
    ? isActiveTask({ group: task.group })
    : !["completed", "failed", "cancelled", "stopped"].includes(task.status);
  const [view, setView] = useState<RoomView | null>(null);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState<RoomFilter>("all");
  const [target, setTarget] = useState("all");
  const [kind, setKind] = useState<"announce" | "info" | "question">("announce");
  const [draft, setDraft] = useState("");
  const [caret, setCaret] = useState(0);
  const [mentionDismissedAt, setMentionDismissedAt] = useState<number | null>(null);
  const [mentionIndex, setMentionIndex] = useState(0);
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState("");
  const [refreshTick, setRefreshTick] = useState(0);
  const lastIdRef = useRef(0);
  const composingRef = useRef(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const filters = useMemo<{ id: RoomFilter; label: string }[]>(
    () => [
      { id: "all", label: tx("全部", "All") },
      { id: "interface", label: tx("接口", "Interface") },
      { id: "unanswered", label: tx("待回答", "Unanswered") },
    ],
    [tx],
  );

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
        id: isEmployeeMode ? "lead" : "planner",
        target: isEmployeeMode ? "lead" : "planner",
        label: isEmployeeMode ? "Lead" : "Planner",
        kind: "planner",
        presence: active ? "online" : "offline",
      },
    ];
    const seen = new Set<string>(["planner", "lead"]);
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
  }, [active, isEmployeeMode, view?.seats, task.roles]);

  const directiveTargets = useMemo(() => {
    const options: { value: string; label: string }[] = [
      { value: "all", label: tx("@all（广播全体）", "@all (broadcast)") },
      isEmployeeMode
        ? { value: "lead", label: tx("@lead（Bot 协调者）", "@lead (Bot Coordinator)") }
        : { value: "planner", label: tx("@planner（规划者）", "@planner (planner)") },
    ];
    const added = new Set<string>(options.map((o) => o.value));
    for (const seat of view?.seats ?? []) {
      if (!added.has(seat.role)) {
        added.add(seat.role);
        options.push({ value: seat.role, label: `@${seat.role}${tx("（角色）", " (role)")}` });
      }
      if (!added.has(seat.seat)) {
        added.add(seat.seat);
        options.push({ value: seat.seat, label: `@${seat.seat}${tx("（席位）", " (seat)")}` });
      }
    }
    return options;
  }, [isEmployeeMode, tx, view?.seats]);

  const mentionCandidates = useMemo<RoomMentionCandidate[]>(() => {
    const list: RoomMentionCandidate[] = [
      {
        id: "broadcast:all",
        token: "all",
        label: "@all",
        description: tx("广播至协作室全体成员", "Broadcast to everyone in the room"),
        kind: "broadcast",
      },
      {
        id: "coord:lead",
        token: "lead",
        label: "@lead",
        description: tx("任务协调 Bot", "Task Coordinator Bot"),
        kind: "coordinator",
        presence: active ? "online" : "offline",
      },
    ];
    if (!isEmployeeMode) {
      list.push({
        id: "coord:planner",
        token: "planner",
        label: "@planner",
        description: tx("任务规划者", "Task planner"),
        kind: "coordinator",
        presence: active ? "online" : "offline",
      });
    }
    const seen = new Set<string>(list.map((c) => c.token));
    for (const seat of view?.seats ?? []) {
      if (!seen.has(seat.seat)) {
        seen.add(seat.seat);
        list.push({
          id: `seat:${seat.seat}`,
          token: seat.seat,
          label: `@${seat.seat}`,
          description:
            seat.kind === "review"
              ? tx(
                  `同行质询评审 · ${localizedPresence(seat.presence, locale)}`,
                  `Peer critic reviewer · ${localizedPresence(seat.presence, locale)}`,
                )
              : tx(
                  `执行席位 (${seat.role}) · ${localizedPresence(seat.presence, locale)}`,
                  `Worker seat (${seat.role}) · ${localizedPresence(seat.presence, locale)}`,
                ),
          kind: seat.kind === "review" ? "review" : "work",
          presence: seat.presence,
        });
      }
      if (seat.role && !seen.has(seat.role)) {
        seen.add(seat.role);
        list.push({
          id: `role:${seat.role}`,
          token: seat.role,
          label: `@${seat.role}`,
          description:
            seat.kind === "review"
              ? tx("评审角色", "Review role")
              : tx("执行角色", "Worker role"),
          kind: seat.kind === "review" ? "review" : "work",
          presence: seat.presence,
        });
      }
    }
    for (const customRole of task.roles ?? []) {
      if (!seen.has(customRole.id)) {
        seen.add(customRole.id);
        list.push({
          id: `custom:${customRole.id}`,
          token: customRole.id,
          label: `@${customRole.id}`,
          description: customRole.kind === "review" ? tx("评审角色", "Review role") : tx("执行角色", "Worker role"),
          kind: customRole.kind === "review" ? "review" : "work",
          presence: "planned",
        });
      }
    }
    return list;
  }, [active, isEmployeeMode, locale, task.roles, tx, view?.seats]);

  const activeTrigger = useMemo(() => {
    const trigger = findRoomMentionTrigger(draft, caret);
    if (!trigger) return null;
    if (mentionDismissedAt !== null && mentionDismissedAt === trigger.start) return null;
    return trigger;
  }, [draft, caret, mentionDismissedAt]);

  const mentionSuggestions = useMemo(() => {
    if (!activeTrigger) return [];
    const q = activeTrigger.query.toLowerCase();
    return mentionCandidates
      .filter((item) => {
        if (!q) return true;
        return (
          item.token.toLowerCase().includes(q)
          || item.label.toLowerCase().includes(q)
          || item.description.toLowerCase().includes(q)
        );
      })
      .slice(0, 8);
  }, [activeTrigger, mentionCandidates]);

  const safeMentionIndex = mentionSuggestions.length === 0 ? 0 : Math.min(mentionIndex, mentionSuggestions.length - 1);

  const insertMention = useCallback(
    (candidate: RoomMentionCandidate) => {
      if (!activeTrigger) return;
      const before = draft.slice(0, activeTrigger.start);
      const after = draft.slice(activeTrigger.end);
      const insertion = `@${candidate.token} `;
      const nextDraft = `${before}${insertion}${after}`;
      const nextCaret = before.length + insertion.length;
      setDraft(nextDraft);
      setCaret(nextCaret);
      setMentionIndex(0);
      setMentionDismissedAt(null);
      window.requestAnimationFrame(() => {
        const el = textareaRef.current;
        if (el) {
          el.focus();
          el.setSelectionRange(nextCaret, nextCaret);
        }
      });
    },
    [activeTrigger, draft],
  );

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
    // If target is still default "all" and the body already contains a specific @mention,
    // omit `to` so the backend routes only to the mentioned seat(s) instead of broadcasting to everyone.
    const explicitTo = target === "all" && hasSpecificMentionInBody(body) ? undefined : [target];
    try {
      await postTaskRoomMessage(taskId, {
        ...(explicitTo ? { to: explicitTo } : {}),
        kind,
        body,
      });
      setDraft("");
      setCaret(0);
      setMentionDismissedAt(null);
      await loadRoom(undefined, false);
    } catch (err) {
      setSendError(errorText(err));
    } finally {
      setSending(false);
    }
  };

  return (
    <section
      aria-label={tx("AgentRoom 协作室", "AgentRoom")}
      className="flex min-h-0 min-w-0 flex-1 flex-col bg-background"
    >
      <div className="shrink-0 space-y-2.5 border-b border-border/80 bg-muted/20 px-4 py-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <MessagesSquare className="h-4 w-4 text-primary" aria-hidden="true" />
            <h2 className="text-sm font-semibold text-foreground">
              {tx("AgentRoom 实时协作室", "AgentRoom")}
            </h2>
            {view && (
              <span className="text-xs text-muted-foreground tabular-nums">
                {tx(`${view.counts.messages} 条消息`, `${view.counts.messages} messages`)}
                {view.counts.unanswered > 0
                  ? tx(` · ${view.counts.unanswered} 待回答`, ` · ${view.counts.unanswered} unanswered`)
                  : ""}
              </span>
            )}
          </div>
          <div className="flex items-center gap-1.5">
            <div role="tablist" aria-label={tx("协作室消息筛选", "Room message filter")} className="inline-flex rounded-md border border-border/80 bg-background p-0.5">
              {filters.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  role="tab"
                  aria-selected={filter === item.id}
                  onClick={() => setFilter(item.id)}
                  className={cn(
                    "rounded px-2 py-0.5 text-xs font-medium transition-colors pointer-coarse:min-h-11",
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
              aria-label={tx("刷新协作室", "Refresh room")}
              onClick={() => setRefreshTick((n) => n + 1)}
              className="h-7 w-7 p-0 text-muted-foreground hover:text-foreground pointer-coarse:h-11 pointer-coarse:w-11"
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            </Button>
          </div>
        </div>

        <div aria-label={tx("活跃角色拓扑", "Active role topology")} className="flex flex-wrap items-center gap-1.5">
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
                title={`${pill.label} · ${localizedPresence(pill.presence, locale)}`}
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs transition-colors pointer-coarse:min-h-11",
                  selected
                    ? "border-primary/60 bg-primary/12 text-primary"
                    : "border-border/80 bg-background text-foreground hover:bg-accent/60",
                  !selectable && "cursor-default opacity-80 hover:bg-background",
                )}
              >
                <Icon className={cn("h-3 w-3 shrink-0", tone)} aria-hidden="true" />
                <span className="font-mono text-[11px]">{pill.label}</span>
                <span className="text-[10px] text-muted-foreground">
                  {pill.kind === "planner"
                    ? tx("编排", "Lead")
                    : pill.kind === "review"
                      ? tx("评审", "Review")
                      : tx("执行", "Work")}
                </span>
              </button>
            );
          })}
        </div>
      </div>

      <div className="min-h-0 flex-1 space-y-2.5 overflow-y-auto px-4 py-3">
        {error && (
          <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
            {tx(`协作室加载失败：${error}`, `Failed to load room: ${error}`)}
          </div>
        )}

        {!view && !error ? (
          <p role="status" className="text-xs text-muted-foreground">
            {tx("正在加载协作室消息…", "Loading room messages…")}
          </p>
        ) : !roomEnabled ? (
          <p className="rounded-md border border-border/80 bg-muted/30 px-3 py-2 text-xs text-muted-foreground">
            {tx("当前项目已关闭 AgentRoom，可在项目设置中重新开启。", "AgentRoom is disabled for this project.")}
          </p>
        ) : visibleMessages.length === 0 ? (
          <div className="rounded-lg border border-dashed border-border/80 px-4 py-6 text-center text-xs text-muted-foreground">
            {tx("暂无协作室消息。你可以直接在下方输入 @ 提及席位发送指令或向全体成员广播。", "No room messages yet. Type @ below to mention a seat or broadcast.")}
          </div>
        ) : (
          visibleMessages.map((msg) => {
            const Icon = KIND_ICON[msg.kind] ?? Info;
            const isOperator = msg.from === "operator";
            const isCircuitBreak =
              msg.delivery_state === "circuit_broken"
              || msg.reason === "ping_pong_circuit_break"
              || msg.reason === "ping_pong";
            const deliveryMeta = deliveryStateBadge(msg.delivery_state, locale);
            const resolvedText = resolvedByLabel(msg.resolved_by, locale);

            return (
              <article
                key={msg.id}
                data-room-message={msg.id}
                data-thread-id={msg.thread_id ?? undefined}
                className={cn(
                  "space-y-1.5 rounded-lg border p-3 text-xs",
                  isCircuitBreak
                    ? "border-destructive/50 bg-destructive/5"
                    : isOperator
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
                    {msg.thread_id != null && (
                      <span
                        data-room-thread-chip={msg.thread_id}
                        className="rounded border border-border/70 bg-muted/40 px-1.5 py-0 font-mono text-[10px] text-muted-foreground"
                      >
                        #T{msg.thread_id}
                      </span>
                    )}
                    {typeof msg.round_no === "number" && msg.round_no > 1 && (
                      <Badge
                        variant={msg.round_no >= 3 ? "warning" : "outline"}
                        data-room-round-badge={msg.round_no}
                        className="px-1.5 py-0 font-mono text-[10px] tabular-nums"
                      >
                        {tx(`第 ${msg.round_no} 轮`, `R${msg.round_no}`)}
                      </Badge>
                    )}
                    {isCircuitBreak && (
                      <Badge
                        variant="destructive"
                        data-room-circuit-break-badge=""
                        className="gap-1 px-1.5 py-0 text-[10px]"
                      >
                        <ShieldAlert className="h-2.5 w-2.5" aria-hidden="true" />
                        <span>{tx("3 轮硬熔断", "3-round circuit-break")}</span>
                      </Badge>
                    )}
                    {deliveryMeta && msg.delivery_state !== "circuit_broken" && (
                      <Badge
                        variant={deliveryMeta.variant}
                        data-room-delivery-state={msg.delivery_state}
                        className="px-1.5 py-0 text-[10px]"
                      >
                        {deliveryMeta.label}
                      </Badge>
                    )}
                    {resolvedText && (
                      <Badge
                        variant={msg.resolved_by === "timed_out" ? "warning" : "success"}
                        data-room-resolved-by={msg.resolved_by ?? undefined}
                        className="px-1.5 py-0 text-[10px]"
                      >
                        {resolvedText}
                      </Badge>
                    )}
                    {msg.via === "operator_direct" && (
                      <Badge
                        variant="secondary"
                        data-room-via="operator_direct"
                        className="px-1.5 py-0 text-[10px]"
                      >
                        {tx("直聊镜像", "Direct chat")}
                      </Badge>
                    )}
                    {msg.reply_to && (
                      <span className="text-[11px] text-muted-foreground">
                        {tx(`回复 #${msg.reply_to}`, `re #${msg.reply_to}`)}
                      </span>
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

      <div className="relative shrink-0 space-y-2 border-t border-border bg-muted/15 px-4 py-3">
        {sendError && (
          <p role="alert" className="text-xs text-destructive">
            {tx(`发送失败：${sendError}`, `Send failed: ${sendError}`)}
          </p>
        )}

        {/* @mention autocomplete popup */}
        {canSend && mentionSuggestions.length > 0 && (
          <div
            role="listbox"
            data-room-mention-popup=""
            aria-label={tx("@提及席位补全", "@mention seat suggestions")}
            className="overflow-hidden rounded-lg border border-border bg-card shadow-lg"
          >
            <div className="flex items-center justify-between gap-2 border-b border-border/60 bg-muted/30 px-2.5 py-1 text-[10px] text-muted-foreground">
              <span>{tx("@提及协作室成员", "@mention room members")}</span>
              <span className="font-mono">
                {tx("↑↓ 选择 · Enter/Tab 确认 · Esc 关闭", "↑↓ Move · Enter/Tab Insert · Esc Close")}
              </span>
            </div>
            <div className="max-h-48 overflow-y-auto p-1">
              {mentionSuggestions.map((candidate, idx) => {
                const isSelected = idx === safeMentionIndex;
                const PresenceIcon = candidate.presence ? (PRESENCE_UI[candidate.presence]?.icon ?? Circle) : null;
                const presenceTone = candidate.presence ? (PRESENCE_UI[candidate.presence]?.tone ?? "text-muted-foreground") : "";
                return (
                  <button
                    key={candidate.id}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    data-room-mention-option={candidate.token}
                    onMouseDown={(event) => {
                      event.preventDefault();
                      insertMention(candidate);
                    }}
                    onMouseEnter={() => setMentionIndex(idx)}
                    className={cn(
                      "flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-xs transition-colors pointer-coarse:min-h-11",
                      isSelected ? "bg-primary/12 text-foreground" : "text-foreground/85 hover:bg-accent/70",
                    )}
                  >
                    {PresenceIcon && <PresenceIcon className={cn("h-3 w-3 shrink-0", presenceTone)} aria-hidden="true" />}
                    <span className="shrink-0 font-mono font-semibold text-primary">{candidate.label}</span>
                    <span className="min-w-0 flex-1 truncate text-muted-foreground">{candidate.description}</span>
                  </button>
                );
              })}
            </div>
          </div>
        )}

        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label={tx("指令目标角色", "Directive target")}
            value={target}
            disabled={!canSend}
            onChange={(event) => setTarget(event.target.value)}
            className="h-8 rounded-md border border-input bg-background px-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50 pointer-coarse:h-11"
          >
            {directiveTargets.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
          <select
            aria-label={tx("指令类型", "Message kind")}
            value={kind}
            disabled={!canSend}
            onChange={(event) => setKind(event.target.value as "announce" | "info" | "question")}
            className="h-8 rounded-md border border-input bg-background px-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50 pointer-coarse:h-11"
          >
            <option value="announce">{tx("公告指令", "Announcement")}</option>
            <option value="info">{tx("信息同步", "Info")}</option>
            <option value="question">{tx("提问", "Question")}</option>
          </select>
          {!active && (
            <span className="text-xs text-muted-foreground">
              {tx("任务已结束，协作室只读", "Task ended; room is read-only")}
            </span>
          )}
        </div>
        <div className="flex items-end gap-2">
          <textarea
            ref={textareaRef}
            aria-label={tx("协作室指令内容", "Room message content")}
            rows={2}
            disabled={!canSend}
            placeholder={
              !active
                ? tx("任务已结束，无法继续发送指令", "Task ended; cannot send messages")
                : !roomEnabled
                  ? tx("当前项目未开启协作室", "AgentRoom is disabled for this project")
                  : tx(
                      `输入 @ 提及席位，或向 ${target === "all" ? "全体成员" : `@${target}`} 发送指令（⌘/Ctrl + Enter 发送）…`,
                      `Type @ to mention a seat, or send to ${target === "all" ? "everyone" : `@${target}`} (⌘/Ctrl + Enter)…`,
                    )
            }
            value={draft}
            onCompositionStart={() => {
              composingRef.current = true;
            }}
            onCompositionEnd={(event) => {
              composingRef.current = false;
              const nextVal = event.currentTarget.value;
              const nextCaret = event.currentTarget.selectionStart ?? nextVal.length;
              setDraft(nextVal);
              setCaret(nextCaret);
              setMentionDismissedAt(null);
            }}
            onChange={(event) => {
              const nextVal = event.target.value;
              const nextCaret = event.target.selectionStart ?? nextVal.length;
              setDraft(nextVal);
              setCaret(nextCaret);
              setMentionIndex(0);
              setMentionDismissedAt(null);
            }}
            onSelect={(event) => {
              setCaret(event.currentTarget.selectionStart ?? draft.length);
            }}
            onBlur={() => {
              if (activeTrigger) setMentionDismissedAt(activeTrigger.start);
            }}
            onKeyDown={(event) => {
              // Strictly respect Chinese / CJK IME composition so Enter/Arrow keys never hijack candidate selection.
              if (composingRef.current || event.nativeEvent.isComposing || event.keyCode === 229) {
                return;
              }
              if (mentionSuggestions.length > 0) {
                if (event.key === "ArrowDown") {
                  event.preventDefault();
                  setMentionIndex((i) => (i + 1) % mentionSuggestions.length);
                  return;
                }
                if (event.key === "ArrowUp") {
                  event.preventDefault();
                  setMentionIndex((i) => (i - 1 + mentionSuggestions.length) % mentionSuggestions.length);
                  return;
                }
                if ((event.key === "Enter" && !event.metaKey && !event.ctrlKey) || event.key === "Tab") {
                  event.preventDefault();
                  insertMention(mentionSuggestions[safeMentionIndex]);
                  return;
                }
                if (event.key === "Escape") {
                  event.preventDefault();
                  if (activeTrigger) setMentionDismissedAt(activeTrigger.start);
                  return;
                }
              }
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
            className="h-10 shrink-0 gap-1.5 pointer-coarse:min-h-11"
          >
            <Send className="h-3.5 w-3.5" aria-hidden="true" />
            {sending ? tx("发送中…", "Sending…") : tx("发送指令", "Send")}
          </Button>
        </div>
      </div>
    </section>
  );
}
