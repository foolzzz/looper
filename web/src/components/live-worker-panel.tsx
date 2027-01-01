import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertCircle,
  ArrowLeft,
  Brain,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Cpu,
  FileCode2,
  FileText,
  Loader2,
  MessagesSquare,
  OctagonX,
  RefreshCw,
  ScrollText,
  Send,
  ShieldCheck,
  Terminal,
  Wrench,
  X,
  Zap,
} from "lucide-react";
import { ConsensusStatusBadge } from "@/components/consensus-badge";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  mergeLiveWorkerDetail,
  readLiveWorker,
  sendToLiveWorker,
  setLiveWorkerReview,
  stopLiveWorker,
  type LiveWorkerConsensus,
  type LiveWorkerDetail,
  type LiveWorkerEvent,
  type LiveWorkerEventKind,
  type LiveWorkerInterruptStatus,
  type LiveWorkerReviewVerdict,
  type LiveWorkerRoomMessage,
  type LiveWorkerState,
  type LiveWorkerSummary,
  type SetLiveWorkerReviewResponse,
} from "@/lib/api-live-workers";
import type { WorkerSpecialist } from "@/lib/specialists-api";
import { useWorkLocale, type Locale } from "@/lib/i18n";
import {
  realtimeHub,
  type LiveWorkerDeltaEvent,
  type LiveWorkerStateEvent,
  type RealtimeHub,
  type RoomMessageEvent,
} from "@/lib/realtime-hub";
import { errorText } from "@/lib/use-action";
import { usePersistedDraft } from "@/lib/work-draft-store";
import { formatWhen } from "@/lib/work";
import { cn } from "@/lib/utils";
import { historyHref } from "@/pages/agent-history";

const DISCONNECTED_FALLBACK_POLL_MS = 10_000;
export const MAX_LIVE_WORKER_EVENTS = 200;
export const MAX_LIVE_WORKER_EVENT_CHARS = 32_768;
export const MAX_LIVE_WORKER_ROOM_MESSAGES = 200;
const MAX_LIVE_WORKER_CACHE_ENTRIES = 32;
const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

interface LiveWorkerSwrEntry {
  detail: LiveWorkerDetail;
  events: LiveWorkerEvent[];
  roomMessages: LiveWorkerRoomMessage[];
}

const liveWorkerSwrCache = new Map<string, LiveWorkerSwrEntry>();

function liveWorkerCacheKey(taskId: string, dispatchId: string): string {
  return `${taskId}\0${dispatchId}`;
}

function readLiveWorkerCache(key: string): LiveWorkerSwrEntry | undefined {
  const entry = liveWorkerSwrCache.get(key);
  if (entry) {
    liveWorkerSwrCache.delete(key);
    liveWorkerSwrCache.set(key, entry);
  }
  return entry;
}

function writeLiveWorkerCache(key: string, entry: LiveWorkerSwrEntry): void {
  liveWorkerSwrCache.delete(key);
  liveWorkerSwrCache.set(key, entry);
  while (liveWorkerSwrCache.size > MAX_LIVE_WORKER_CACHE_ENTRIES) {
    const oldest = liveWorkerSwrCache.keys().next();
    if (oldest.done) break;
    liveWorkerSwrCache.delete(oldest.value);
  }
}

export function clearLiveWorkerPanelCache(): void {
  liveWorkerSwrCache.clear();
}

function capStreamingText(text: string): string {
  if (text.length <= MAX_LIVE_WORKER_EVENT_CHARS) return text;
  return `…\n${text.slice(-(MAX_LIVE_WORKER_EVENT_CHARS - 2))}`;
}

function capEvents(events: LiveWorkerEvent[]): LiveWorkerEvent[] {
  return events.length > MAX_LIVE_WORKER_EVENTS ? events.slice(-MAX_LIVE_WORKER_EVENTS) : events;
}

function nextEventSeq(events: LiveWorkerEvent[]): number {
  let max = 0;
  for (const ev of events) {
    if (ev.seq > max) max = ev.seq;
  }
  return max + 1;
}

export function applyLiveWorkerDelta(
  events: LiveWorkerEvent[],
  delta: LiveWorkerDeltaEvent,
): LiveWorkerEvent[] {
  const ts = typeof delta.ts === "string" && delta.ts ? delta.ts : new Date().toISOString();
  const meta = delta.meta && typeof delta.meta === "object" ? delta.meta : undefined;
  const text = typeof delta.text === "string" ? delta.text : "";

  if (delta.kind === "assistant" || delta.kind === "thinking") {
    if (!text) return events;
    const last = events[events.length - 1];
    if (last && last.kind === delta.kind && last.metadata?.live_stream === true) {
      const next = events.slice();
      next[next.length - 1] = {
        ...last,
        text: capStreamingText(last.text + text),
        created_at: ts,
        metadata: { ...last.metadata, ...(meta ?? {}), live_stream: true },
      };
      return next;
    }
    return capEvents([
      ...events,
      {
        seq: nextEventSeq(events),
        kind: delta.kind,
        text: capStreamingText(text),
        created_at: ts,
        metadata: { ...(meta ?? {}), live_stream: true },
      },
    ]);
  }

  if (delta.kind === "tool_start" || delta.kind === "tool_end") {
    const toolCallId = typeof meta?.tool_call_id === "string" && meta.tool_call_id
      ? meta.tool_call_id
      : typeof meta?.tool_use_id === "string" && meta.tool_use_id
        ? meta.tool_use_id
        : "";
    const running = delta.kind === "tool_start";
    const toolName = typeof meta?.tool_name === "string" && meta.tool_name
      ? meta.tool_name
      : typeof meta?.name === "string" && meta.name
        ? meta.name
        : typeof meta?.label === "string" && meta.label
          ? meta.label
          : "";
    const argsSummary = typeof meta?.args_summary === "string" ? meta.args_summary : "";
    const fallbackLabel = toolName
      ? (argsSummary ? `${toolName} · ${argsSummary}` : toolName)
      : "";
    const resolvedText = capStreamingText(text || fallbackLabel);
    const normalizedMeta: Record<string, unknown> = {
      ...(meta ?? {}),
      ...(toolCallId ? { tool_call_id: toolCallId, tool_use_id: toolCallId } : {}),
      ...(toolName ? { tool_name: toolName } : {}),
      ...(argsSummary ? { args_summary: argsSummary } : {}),
      ...(delta.kind === "tool_start" ? { started_at: typeof meta?.started_at === "string" ? meta.started_at : ts } : {}),
      running,
    };
    if (toolCallId) {
      const idx = events.findIndex(
        (ev) =>
          ev.kind === "tool"
          && (ev.metadata?.tool_call_id === toolCallId || ev.metadata?.tool_use_id === toolCallId),
      );
      if (idx >= 0) {
        const existing = events[idx];
        const next = events.slice();
        next[idx] = {
          ...existing,
          text: resolvedText || existing.text,
          created_at: ts,
          metadata: {
            ...(existing.metadata ?? {}),
            ...normalizedMeta,
            started_at: existing.metadata?.started_at ?? normalizedMeta.started_at,
            running: existing.metadata?.running === false && running ? false : running,
          },
        };
        return next;
      }
    }
    return capEvents([
      ...events,
      {
        seq: nextEventSeq(events),
        kind: "tool",
        text: resolvedText,
        created_at: ts,
        metadata: normalizedMeta,
      },
    ]);
  }

  const mappedKind: LiveWorkerEventKind =
    delta.kind === "steer" || delta.kind === "done" || delta.kind === "error"
      ? delta.kind
      : "assistant";
  return capEvents([
    ...events,
    {
      seq: nextEventSeq(events),
      kind: mappedKind,
      text: capStreamingText(text),
      created_at: ts,
      ...(meta ? { metadata: meta } : {}),
    },
  ]);
}

export function applyLiveWorkerState(
  prev: LiveWorkerDetail,
  payload: LiveWorkerStateEvent,
): LiveWorkerDetail {
  const next: LiveWorkerDetail = payload.worker && typeof payload.worker === "object"
    ? mergeLiveWorkerDetail(prev, payload.worker)
    : { ...prev };
  if (typeof payload.state === "string" && payload.state) {
    next.state = payload.state as LiveWorkerState;
  }
  if (payload.review_verdict !== undefined) {
    next.review_verdict = payload.review_verdict as LiveWorkerReviewVerdict;
  }
  if (typeof payload.ts === "string" && payload.ts) {
    next.updated_at = payload.ts;
  }
  return next;
}

export function liveWorkerStateLabel(state: LiveWorkerState, locale: Locale = "zh"): string {
  const en = locale === "en";
  switch (state) {
    case "starting":
      return en ? "Starting" : "启动中";
    case "working":
      return en ? "Working" : "工作中";
    case "idle":
      return en ? "Idle (Keep-alive)" : "待命保活";
    case "stopping":
      return en ? "Stopping" : "停止中";
    case "released":
      return en ? "Released" : "已释放";
    case "failed":
      return en ? "Failed" : "失败";
    default:
      return state;
  }
}

export function liveWorkerStateDotClass(state: LiveWorkerState): string {
  switch (state) {
    case "working":
    case "starting":
      return "bg-primary";
    case "idle":
    case "stopping":
      return "bg-warning";
    case "failed":
      return "bg-destructive";
    case "released":
    default:
      return "bg-muted-foreground/60";
  }
}

export function isLiveWorkerWorkingState(state: LiveWorkerState): boolean {
  return state === "working" || state === "starting";
}

export function LiveWorkerStateIndicator({
  state,
  className,
}: {
  state: LiveWorkerState;
  className?: string;
}) {
  if (isLiveWorkerWorkingState(state)) {
    return (
      <Loader2
        aria-hidden="true"
        data-live-worker-spinner={state}
        className={cn("h-3 w-3 shrink-0 motion-safe:animate-spin text-primary", className)}
      />
    );
  }
  return (
    <span
      aria-hidden="true"
      className={cn("h-1.5 w-1.5 shrink-0 rounded-full", liveWorkerStateDotClass(state), className)}
    />
  );
}

export function liveWorkerStateBadgeVariant(
  state: LiveWorkerState,
): "default" | "secondary" | "success" | "warning" | "destructive" | "outline" {
  switch (state) {
    case "working":
    case "starting":
      return "default";
    case "idle":
    case "stopping":
      return "warning";
    case "failed":
      return "destructive";
    case "released":
    default:
      return "secondary";
  }
}

export function liveWorkerVerdictLabel(
  verdict: LiveWorkerReviewVerdict,
  locale: Locale = "zh",
): string {
  const en = locale === "en";
  switch (verdict) {
    case "approved":
      return en ? "Approved" : "已通过";
    case "changes_requested":
      return en ? "Changes requested" : "需修改";
    case "pending":
      return en ? "Pending" : "待定";
    default:
      return "";
  }
}

export function liveWorkerVerdictVariant(
  verdict: LiveWorkerReviewVerdict,
): "success" | "warning" | "outline" {
  if (verdict === "approved") return "success";
  if (verdict === "changes_requested") return "warning";
  return "outline";
}

export function formatCacheHitPercent(ratio: number): number {
  if (!Number.isFinite(ratio) || ratio <= 0) return 0;
  const pct = ratio <= 1 ? ratio * 100 : ratio;
  return Math.max(0, Math.min(100, Math.round(pct)));
}

function formatToolElapsedMs(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

export interface ToolTimelineEntry {
  id: string;
  toolName: string;
  argsSummary: string;
  running: boolean;
  isError: boolean;
  elapsedMs: number | null;
  startedAt: string | null;
  resultPreview: string;
  turnIndex: number;
}

export function extractToolTimelineEntries(events: LiveWorkerEvent[]): ToolTimelineEntry[] {
  const entries: ToolTimelineEntry[] = [];
  let turnIndex = 0;
  for (const ev of events) {
    if (ev.kind === "turn_start") {
      turnIndex += 1;
      continue;
    }
    if (ev.kind !== "tool") continue;
    const meta = ev.metadata ?? {};
    const toolName = typeof meta.tool_name === "string" && meta.tool_name
      ? meta.tool_name
      : typeof meta.name === "string" && meta.name
        ? meta.name
        : typeof meta.label === "string" && meta.label
          ? meta.label
          : ev.text.split(/\s+/)[0] || "tool";
    const argsSummary = typeof meta.args_summary === "string" && meta.args_summary
      ? meta.args_summary
      : ev.text && ev.text !== toolName
        ? ev.text
        : "";
    const running = meta.running === true;
    const isError = meta.is_error === true;
    const elapsedMs = typeof meta.elapsed_ms === "number" && Number.isFinite(meta.elapsed_ms)
      ? meta.elapsed_ms
      : null;
    const startedAt = typeof meta.started_at === "string" ? meta.started_at : ev.created_at;
    const resultPreview = typeof meta.result_preview === "string" ? meta.result_preview : "";
    const id = typeof meta.tool_call_id === "string" && meta.tool_call_id
      ? meta.tool_call_id
      : typeof meta.tool_use_id === "string" && meta.tool_use_id
        ? meta.tool_use_id
        : `tool-${ev.seq}`;
    entries.push({
      id,
      toolName,
      argsSummary,
      running,
      isError,
      elapsedMs,
      startedAt,
      resultPreview,
      turnIndex,
    });
  }
  return entries;
}

function LiveWorkerToolTimeline({
  events,
  locale,
}: {
  events: LiveWorkerEvent[];
  locale: Locale;
}) {
  const tx = (zh: string, en: string) => (locale === "en" ? en : zh);
  const entries = extractToolTimelineEntries(events);
  const [expandedToolIds, setExpandedToolIds] = useState<Record<string, boolean>>({});
  const [showPastTurns, setShowPastTurns] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const hasRunning = entries.some((e) => e.running);
  useEffect(() => {
    if (!hasRunning) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 250);
    return () => window.clearInterval(timer);
  }, [hasRunning]);

  if (entries.length === 0) return null;

  const latestTurn = entries[entries.length - 1].turnIndex;
  const currentTurnEntries = entries.filter((e) => e.turnIndex === latestTurn);
  const pastTurnEntries = entries.filter((e) => e.turnIndex < latestTurn);
  const displayed = showPastTurns ? entries : currentTurnEntries;

  const toggleExpand = (id: string) => {
    setExpandedToolIds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  return (
    <div
      data-live-worker-tool-timeline=""
      className="space-y-1.5 rounded-lg border border-border/70 bg-card/60 p-2.5"
    >
      <div className="flex items-center justify-between gap-2 text-[11px] font-medium text-muted-foreground">
        <span className="inline-flex items-center gap-1.5">
          <Wrench className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
          <span>{tx("实时工具时间线", "Live tool timeline")}</span>
          <span className="rounded bg-muted/80 px-1.5 py-0 font-mono text-[10px] tabular-nums">
            {entries.length}
          </span>
        </span>
        {pastTurnEntries.length > 0 && (
          <button
            type="button"
            data-tool-timeline-toggle-past=""
            onClick={() => setShowPastTurns((prev) => !prev)}
            className="rounded px-1.5 py-0.5 text-[10px] text-muted-foreground hover:bg-accent hover:text-foreground"
          >
            {showPastTurns
              ? tx("折叠过往轮次", "Collapse past turns")
              : tx(`展开过往 ${pastTurnEntries.length} 条`, `Show ${pastTurnEntries.length} earlier`)}
          </button>
        )}
      </div>

      <ol className="space-y-1">
        {displayed.map((item) => {
          const liveElapsed = item.elapsedMs !== null
            ? item.elapsedMs
            : item.running && item.startedAt
              ? Math.max(0, nowMs - Date.parse(item.startedAt))
              : null;
          const isExpanded = Boolean(expandedToolIds[item.id]);
          const hasPreview = Boolean(item.resultPreview);
          return (
            <li
              key={item.id}
              data-tool-timeline-item={item.id}
              data-tool-timeline-error={item.isError ? "true" : undefined}
              className={cn(
                "rounded-md border px-2 py-1 text-[11px]",
                item.isError
                  ? "border-destructive/40 bg-destructive/8"
                  : item.running
                    ? "border-primary/35 bg-primary/5"
                    : "border-border/60 bg-background/70",
              )}
            >
              <div className="flex items-center gap-2">
                {item.running ? (
                  <Loader2 className="h-3 w-3 shrink-0 text-primary motion-safe:animate-spin" aria-hidden="true" />
                ) : item.isError ? (
                  <span className="h-2 w-2 shrink-0 rounded-full bg-destructive" aria-hidden="true" />
                ) : (
                  <span className="h-2 w-2 shrink-0 rounded-full bg-success" aria-hidden="true" />
                )}
                <span className="shrink-0 font-mono font-semibold text-foreground">
                  {item.toolName}
                </span>
                {item.argsSummary && (
                  <span className="min-w-0 flex-1 truncate font-mono text-[10px] text-muted-foreground" title={item.argsSummary}>
                    {item.argsSummary}
                  </span>
                )}
                {liveElapsed !== null && (
                  <span className="shrink-0 font-mono text-[10px] tabular-nums text-muted-foreground">
                    {formatToolElapsedMs(liveElapsed)}
                  </span>
                )}
                {hasPreview && (
                  <button
                    type="button"
                    data-tool-timeline-expand={item.id}
                    aria-expanded={isExpanded}
                    onClick={() => toggleExpand(item.id)}
                    className="shrink-0 rounded px-1 text-[10px] text-muted-foreground hover:bg-accent hover:text-foreground"
                  >
                    {isExpanded ? tx("收起", "Hide") : tx("结果", "Result")}
                  </button>
                )}
              </div>
              {isExpanded && hasPreview && (
                <pre
                  data-tool-timeline-preview={item.id}
                  className="mt-1.5 max-h-32 overflow-auto whitespace-pre-wrap rounded border border-border/60 bg-muted/35 p-2 font-mono text-[10px] text-foreground/90"
                >
                  {item.resultPreview}
                </pre>
              )}
            </li>
          );
        })}
      </ol>
    </div>
  );
}

function interruptStatusFeedback(
  status: LiveWorkerInterruptStatus,
  seatKey: string,
  locale: Locale,
  deliveryMode?: string,
  fallbackReason?: string | null,
): string {
  const en = locale === "en";
  if (deliveryMode === "queued" && fallbackReason) {
    return en
      ? `Queued for ${seatKey} after current turn (${fallbackReason}).`
      : `已排队等待 ${seatKey} 本轮结束后执行（${fallbackReason}）。`;
  }
  if (deliveryMode === "steer") {
    return en
      ? `Steered ${seatKey} mid-turn.`
      : `已向 ${seatKey} 注入实时追改指令。`;
  }
  switch (status) {
    case "interrupted":
      return en
        ? `Interrupted ${seatKey} and redirected its current turn.`
        : `已打断 ${seatKey} 当前轮次并转向执行。`;
    case "steered":
      return en
        ? `Steered ${seatKey} mid-turn.`
        : `已向 ${seatKey} 注入追改指令。`;
    case "dispatched_idle":
      return en
        ? `Dispatched instruction to idle seat ${seatKey}.`
        : `已派发指令至待命席位 ${seatKey}。`;
    case "resumed":
      return en
        ? `Resumed ${seatKey} with your instruction.`
        : `已唤醒并恢复席位 ${seatKey} 执行。`;
    case "queued_after_turn":
      return en
        ? `Queued instruction for ${seatKey} after its current turn.`
        : `已排队等待 ${seatKey} 当前轮次结束后执行。`;
    default:
      return en ? `Delivered to ${seatKey}.` : `已发送至 ${seatKey}。`;
  }
}

function eventKindMeta(
  kind: LiveWorkerEventKind,
  locale: Locale,
): { label: string; variant: "default" | "secondary" | "success" | "warning" | "destructive" | "outline" } {
  const en = locale === "en";
  switch (kind) {
    case "turn_start":
      return { label: en ? "Turn" : "新轮次", variant: "secondary" };
    case "assistant":
      return { label: en ? "Output" : "输出", variant: "outline" };
    case "thinking":
      return { label: en ? "Thinking" : "思考", variant: "secondary" };
    case "tool":
      return { label: en ? "Tool" : "工具", variant: "secondary" };
    case "steer":
      return { label: en ? "Steer" : "追改", variant: "default" };
    case "interrupt":
      return { label: en ? "Interrupt" : "打断", variant: "warning" };
    case "room":
      return { label: en ? "Room" : "协作室", variant: "default" };
    case "done":
      return { label: en ? "Done" : "完成", variant: "success" };
    case "error":
      return { label: en ? "Error" : "错误", variant: "destructive" };
    default:
      return { label: kind, variant: "outline" };
  }
}

function roomMessageKindLabel(kind: string, locale: Locale): string {
  const en = locale === "en";
  switch (kind) {
    case "question":
      return en ? "Question" : "提问";
    case "answer":
      return en ? "Answer" : "回复";
    case "interface":
      return en ? "Interface" : "接口契约";
    case "announce":
      return en ? "Announce" : "通告";
    case "info":
      return en ? "Info" : "信息";
    case "instruct":
      return en ? "Instruct" : "指令";
    case "status":
      return en ? "Status" : "状态";
    default:
      return kind;
  }
}

function formatClock(iso: string | null | undefined, locale: Locale): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleTimeString(locale === "en" ? "en-US" : "zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export interface LiveWorkerReviewToggleProps {
  taskId: string;
  reviewEnabled: boolean;
  globalReviewEnabled?: boolean;
  onReviewChanged?: (res: SetLiveWorkerReviewResponse) => void;
  onNotice?: (message: string) => void;
  onError?: (message: string) => void;
  className?: string;
}

export function LiveWorkerReviewToggle({
  taskId,
  reviewEnabled,
  globalReviewEnabled = false,
  onReviewChanged,
  onNotice,
  onError,
  className,
}: LiveWorkerReviewToggleProps) {
  const { tx } = useWorkLocale();
  const [busyMode, setBusyMode] = useState<"task" | "global" | null>(null);
  const [localNotice, setLocalNotice] = useState<string | null>(null);
  const [localError, setLocalError] = useState<string | null>(null);

  const reportNotice = (msg: string) => {
    if (onNotice) onNotice(msg);
    else setLocalNotice(msg);
  };
  const reportError = (msg: string) => {
    if (onError) onError(msg);
    else setLocalError(msg);
  };

  const handleToggleTaskReview = async () => {
    if (busyMode !== null) return;
    const nextEnabled = !reviewEnabled;
    setBusyMode("task");
    setLocalError(null);
    setLocalNotice(null);
    try {
      const res = await setLiveWorkerReview({
        task_id: taskId,
        enabled: nextEnabled,
      });
      onReviewChanged?.(res);
      reportNotice(
        res.review_enabled
          ? tx("已开启本任务异步自动跟审。", "Async shadow review enabled for this task.")
          : tx("已关闭本任务自动跟审。", "Automatic review disabled for this task."),
      );
    } catch (err) {
      reportError(errorText(err));
    } finally {
      setBusyMode(null);
    }
  };

  const handleApplyGlobalDefault = async () => {
    if (busyMode !== null) return;
    setBusyMode("global");
    setLocalError(null);
    setLocalNotice(null);
    try {
      const res = await setLiveWorkerReview({
        task_id: taskId,
        enabled: reviewEnabled,
        apply_globally: true,
      });
      onReviewChanged?.(res);
      reportNotice(
        res.global_review_enabled
          ? tx("已将自动跟审设为全局默认：异步开。", "Global default updated: Async Review On.")
          : tx("已将自动跟审设为全局默认：关。", "Global default updated: Review Off."),
      );
    } catch (err) {
      reportError(errorText(err));
    } finally {
      setBusyMode(null);
    }
  };

  const isGlobalMatch = globalReviewEnabled === reviewEnabled;

  return (
    <div
      data-live-worker-review-controls=""
      className={cn("inline-flex flex-wrap items-center gap-1", className)}
    >
      <button
        type="button"
        data-live-worker-review-toggle=""
        aria-pressed={reviewEnabled}
        disabled={busyMode !== null}
        onClick={() => void handleToggleTaskReview()}
        title={
          reviewEnabled
            ? tx("点击关闭本任务自动跟审", "Click to turn off automatic review for this task")
            : tx("点击开启本任务异步自动跟审", "Click to enable async shadow review for this task")
        }
        className={cn(
          "inline-flex shrink-0 items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] font-medium transition-colors disabled:opacity-50 pointer-coarse:min-h-9",
          FOCUS,
          reviewEnabled
            ? "border-primary/35 bg-primary/12 text-primary hover:bg-primary/18"
            : "border-border/70 bg-muted/45 text-muted-foreground hover:bg-accent hover:text-foreground",
        )}
      >
        {busyMode === "task" ? (
          <Loader2 className="h-3 w-3 shrink-0 motion-safe:animate-spin" aria-hidden="true" />
        ) : (
          <ShieldCheck
            className={cn("h-3 w-3 shrink-0", reviewEnabled ? "text-primary" : "text-muted-foreground")}
            aria-hidden="true"
          />
        )}
        <span>
          {reviewEnabled
            ? tx("自动跟审: 异步开", "Review: Async On")
            : tx("自动跟审: 关", "Review: Off")}
        </span>
      </button>
      <button
        type="button"
        data-live-worker-review-global=""
        disabled={busyMode !== null}
        onClick={() => void handleApplyGlobalDefault()}
        title={
          globalReviewEnabled
            ? tx("将当前状态设为全局默认（当前全局默认：开）", "Apply as global default (currently On)")
            : tx("将当前状态设为全局默认（当前全局默认：关）", "Apply as global default (currently Off)")
        }
        className={cn(
          "inline-flex shrink-0 items-center gap-1 rounded-md px-1.5 py-0.5 text-[10px] transition-colors disabled:opacity-50 pointer-coarse:min-h-9",
          FOCUS,
          isGlobalMatch
            ? "text-muted-foreground/80 hover:bg-accent hover:text-foreground"
            : "text-primary hover:bg-primary/10",
        )}
      >
        {busyMode === "global" && (
          <Loader2 className="h-2.5 w-2.5 shrink-0 motion-safe:animate-spin" aria-hidden="true" />
        )}
        <span>{tx("设为全局默认", "Set global default")}</span>
      </button>
      {localError && (
        <span
          role="alert"
          data-live-worker-review-error=""
          className="inline-flex items-center gap-1 rounded bg-destructive/10 px-1.5 py-0.5 text-[10px] text-destructive"
        >
          <span>{localError}</span>
          <button
            type="button"
            aria-label={tx("关闭跟审错误", "Dismiss review error")}
            onClick={() => setLocalError(null)}
            className={cn("rounded p-0.5 hover:bg-destructive/15", FOCUS)}
          >
            <X className="h-2.5 w-2.5" aria-hidden="true" />
          </button>
        </span>
      )}
      {localNotice && (
        <span
          role="status"
          data-live-worker-review-notice=""
          className="inline-flex items-center gap-1 rounded bg-primary/10 px-1.5 py-0.5 text-[10px] text-foreground"
        >
          <span>{localNotice}</span>
          <button
            type="button"
            aria-label={tx("关闭跟审提示", "Dismiss review notice")}
            onClick={() => setLocalNotice(null)}
            className={cn("rounded p-0.5 hover:bg-accent", FOCUS)}
          >
            <X className="h-2.5 w-2.5" aria-hidden="true" />
          </button>
        </span>
      )}
    </div>
  );
}

export interface LiveWorkerPanelProps {
  taskId: string;
  worker: LiveWorkerSummary;
  projectId?: string | null;
  consensus?: LiveWorkerConsensus | null;
  reviewEnabled?: boolean;
  globalReviewEnabled?: boolean;
  onReviewChanged?: (res: SetLiveWorkerReviewResponse) => void;
  onBack?: () => void;
  onWorkerUpdated?: (worker: LiveWorkerSummary) => void;
  onWorkersChanged?: () => void;
  onPromoted?: (specialist: WorkerSpecialist) => void;
  hub?: RealtimeHub;
  className?: string;
}

export function LiveWorkerPanel({
  taskId,
  worker,
  projectId: _projectId,
  consensus,
  reviewEnabled,
  globalReviewEnabled,
  onReviewChanged,
  onBack,
  onWorkerUpdated,
  onWorkersChanged,
  onPromoted: _onPromoted,
  hub = realtimeHub,
  className,
}: LiveWorkerPanelProps) {
  const { locale, tx } = useWorkLocale();
  const cacheKey = liveWorkerCacheKey(taskId, worker.dispatch_id);
  const initialCached = readLiveWorkerCache(cacheKey);
  const [renderedKey, setRenderedKey] = useState(cacheKey);
  const [detail, setDetail] = useState<LiveWorkerDetail>(() =>
    initialCached ? mergeLiveWorkerDetail(initialCached.detail, worker) : worker,
  );
  const [events, setEvents] = useState<LiveWorkerEvent[]>(() => initialCached?.events ?? []);
  const [roomMessages, setRoomMessages] = useState<LiveWorkerRoomMessage[]>(() => initialCached?.roomMessages ?? []);
  const [loading, setLoading] = useState(() => !initialCached);
  const [refreshing, setRefreshing] = useState(false);
  const [unsupported, setUnsupported] = useState(false);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [systemPromptOpen, setSystemPromptOpen] = useState(false);
  const [systemPromptCopied, setSystemPromptCopied] = useState(false);
  const [draft, setDraft, clearDraft] = usePersistedDraft(`worker:${worker.dispatch_id}`);
  const [deliveryPreference, setDeliveryPreference] = useState<"steer" | "queue">("steer");
  const [sendingMode, setSendingMode] = useState<"steer" | "queue" | "interrupt" | null>(null);
  const [releasing, setReleasing] = useState(false);
  const [errorAlert, setErrorAlert] = useState<string | null>(null);
  const [statusNotice, setStatusNotice] = useState<string | null>(null);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  if (renderedKey !== cacheKey) {
    const cached = readLiveWorkerCache(cacheKey);
    setRenderedKey(cacheKey);
    setDetailsOpen(false);
    setSystemPromptOpen(false);
    setSystemPromptCopied(false);
    setDetail(cached ? mergeLiveWorkerDetail(cached.detail, worker) : worker);
    setEvents(cached?.events ?? []);
    setRoomMessages(cached?.roomMessages ?? []);
    setLoading(!cached);
    setErrorAlert(null);
    setStatusNotice(null);
    setUnsupported(false);
  }

  const mountedRef = useRef(true);
  const onWorkerUpdatedRef = useRef(onWorkerUpdated);
  onWorkerUpdatedRef.current = onWorkerUpdated;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (copyTimerRef.current !== null) {
        clearTimeout(copyTimerRef.current);
        copyTimerRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    setDetail((prev) =>
      prev.dispatch_id === worker.dispatch_id ? mergeLiveWorkerDetail(prev, worker) : worker,
    );
  }, [worker]);

  const fetchSnapshot = useCallback(
    async (signal?: AbortSignal, isManual = false): Promise<LiveWorkerDetail | null> => {
      if (isManual) setRefreshing(true);
      try {
        const res = await readLiveWorker(worker.dispatch_id, { limit: 120, signal });
        if (!mountedRef.current || signal?.aborted) return null;
        if (res === null) {
          setUnsupported(true);
          setLoading(false);
          return null;
        }
        setUnsupported(false);
        setDetail(res.worker);
        setEvents(res.events);
        setRoomMessages(res.room_messages);
        writeLiveWorkerCache(cacheKey, {
          detail: res.worker,
          events: res.events,
          roomMessages: res.room_messages,
        });
        setErrorAlert(null);
        setLoading(false);
        onWorkerUpdatedRef.current?.(res.worker);
        return res.worker;
      } catch (err) {
        if (!mountedRef.current || signal?.aborted) return null;
        setLoading(false);
        setErrorAlert(errorText(err));
        return null;
      } finally {
        if (mountedRef.current && isManual) setRefreshing(false);
      }
    },
    [worker.dispatch_id, cacheKey],
  );

  useEffect(() => {
    const ctrl = new AbortController();
    const hasCached = Boolean(readLiveWorkerCache(cacheKey));
    if (!hasCached) setLoading(true);
    void fetchSnapshot(ctrl.signal, false);
    return () => ctrl.abort();
  }, [cacheKey, fetchSnapshot]);

  const shouldPoll = detail.state === "starting" || detail.state === "working";
  const shouldPollRef = useRef(shouldPoll);
  shouldPollRef.current = shouldPoll;
  const onWorkersChangedRef = useRef(onWorkersChanged);
  onWorkersChangedRef.current = onWorkersChanged;

  // Direct SSE push for live_worker.delta, live_worker.state, and room.message.
  // ZERO periodic polling while SSE is open; slow 10s fallback ONLY when SSE is disconnected.
  useEffect(() => {
    let cancelled = false;
    let fallbackTimer: ReturnType<typeof setTimeout> | undefined;
    let inFlight: AbortController | null = null;

    const clearFallback = () => {
      if (fallbackTimer !== undefined) {
        clearTimeout(fallbackTimer);
        fallbackTimer = undefined;
      }
    };

    const scheduleFallback = () => {
      clearFallback();
      if (
        cancelled
        || !shouldPollRef.current
        || hub.getState() === "open"
        || document.visibilityState === "hidden"
      ) {
        return;
      }
      fallbackTimer = setTimeout(async () => {
        fallbackTimer = undefined;
        if (cancelled || !shouldPollRef.current || hub.getState() === "open" || document.visibilityState === "hidden") {
          return;
        }
        inFlight = new AbortController();
        const latest = await fetchSnapshot(inFlight.signal, false);
        inFlight = null;
        if (cancelled) return;
        if (latest && (latest.state === "starting" || latest.state === "working") && hub.getState() !== "open") {
          scheduleFallback();
        }
      }, DISCONNECTED_FALLBACK_POLL_MS);
    };

    const unsubTopics = hub.subscribe(
      ["live_worker.delta", "live_worker.state", "room.message"],
      (topic, data) => {
        if (cancelled) return;
        if (topic === "live_worker.delta") {
          if (data.dispatch_id !== worker.dispatch_id) return;
          setEvents((prev) => {
            const next = applyLiveWorkerDelta(prev, data as unknown as LiveWorkerDeltaEvent);
            const cached = readLiveWorkerCache(cacheKey);
            if (cached) writeLiveWorkerCache(cacheKey, { ...cached, events: next });
            return next;
          });
          return;
        }
        if (topic === "live_worker.state") {
          if (data.dispatch_id !== worker.dispatch_id) return;
          setDetail((prev) => {
            const next = applyLiveWorkerState(prev, data as unknown as LiveWorkerStateEvent);
            const cached = readLiveWorkerCache(cacheKey);
            if (cached) writeLiveWorkerCache(cacheKey, { ...cached, detail: next });
            onWorkerUpdatedRef.current?.(next);
            return next;
          });
          if (typeof data.review_enabled === "boolean") {
            onWorkersChangedRef.current?.();
          }
          return;
        }
        if (topic === "room.message") {
          const ev = data as unknown as RoomMessageEvent;
          if (ev.task_id !== taskId) return;
          const numericId = typeof ev.message_id === "number" ? ev.message_id : Number(ev.message_id);
          const body = typeof ev.body === "string"
            ? ev.body
            : typeof ev.message?.body === "string"
              ? ev.message.body
              : "";
          const sender = typeof ev.sender === "string" && ev.sender
            ? ev.sender
            : typeof ev.message?.from === "string"
              ? ev.message.from
              : "";
          if (Number.isFinite(numericId) && numericId > 0 && body && sender) {
            setRoomMessages((prev) => {
              if (prev.some((m) => m.id === numericId)) return prev;
              const next = [
                ...prev,
                {
                  id: numericId,
                  sender_seat: sender,
                  kind: typeof ev.kind === "string" ? ev.kind : ev.message?.kind ?? "info",
                  body,
                  created_at: typeof ev.ts === "string" ? ev.ts : ev.message?.at ?? new Date().toISOString(),
                },
              ];
              const bounded = next.length > MAX_LIVE_WORKER_ROOM_MESSAGES
                ? next.slice(-MAX_LIVE_WORKER_ROOM_MESSAGES)
                : next;
              const cached = readLiveWorkerCache(cacheKey);
              if (cached) writeLiveWorkerCache(cacheKey, { ...cached, roomMessages: bounded });
              return bounded;
            });
          }
        }
      },
    );

    let sawDisconnect = hub.getState() === "disconnected";

    const unsubResync = hub.onResync(() => {
      if (!cancelled) void fetchSnapshot(undefined, false);
    });

    const unsubConn = hub.onConnectionChange((nextState, prevState) => {
      if (cancelled) return;
      if (nextState === "open") {
        clearFallback();
        if (sawDisconnect || prevState === "disconnected") {
          sawDisconnect = false;
          void fetchSnapshot(undefined, false);
        }
        return;
      }
      if (nextState === "disconnected") {
        sawDisconnect = true;
      }
      scheduleFallback();
    });

    const onVisibility = () => {
      if (document.visibilityState === "hidden") {
        clearFallback();
      } else if (hub.getState() !== "open") {
        scheduleFallback();
      }
    };

    document.addEventListener("visibilitychange", onVisibility);
    if (hub.getState() !== "open") {
      scheduleFallback();
    }

    return () => {
      cancelled = true;
      clearFallback();
      inFlight?.abort();
      unsubTopics();
      unsubResync();
      unsubConn();
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [worker.dispatch_id, taskId, shouldPoll, hub, fetchSnapshot]);

  const canRelease =
    detail.state === "starting" || detail.state === "working" || detail.state === "idle";
  const isWorking = detail.state === "working";
  const canSend = Boolean(draft.trim()) && sendingMode === null && !releasing && detail.state !== "stopping";
  const canInterrupt = canSend && isWorking;

  const handleRelease = async () => {
    if (releasing || !canRelease) return;
    setReleasing(true);
    setErrorAlert(null);
    setStatusNotice(null);
    try {
      await stopLiveWorker({
        task_id: taskId,
        dispatch_id: detail.dispatch_id,
        action: "release",
      });
      if (!mountedRef.current) return;
      const updated: LiveWorkerDetail = { ...detail, state: "released" };
      setDetail(updated);
      onWorkerUpdatedRef.current?.(updated);
      setStatusNotice(
        tx(`已释放席位 ${detail.seat_key}。`, `Released seat ${detail.seat_key}.`),
      );
      onWorkersChanged?.();
    } catch (err) {
      if (!mountedRef.current) return;
      setErrorAlert(errorText(err));
    } finally {
      if (mountedRef.current) setReleasing(false);
    }
  };

  const handleSend = async (mode: "steer" | "queue" | "interrupt") => {
    const body = draft.trim();
    if (!body || sendingMode !== null || releasing) return;
    if (mode === "interrupt" && !isWorking) return;
    setSendingMode(mode);
    setErrorAlert(null);
    setStatusNotice(null);
    try {
      const res = await sendToLiveWorker({
        task_id: taskId,
        to: detail.seat_key,
        body,
        kind: "instruct",
        delivery: mode,
        interrupt: mode === "interrupt",
      });
      if (!mountedRef.current) return;
      clearDraft();
      setStatusNotice(
        interruptStatusFeedback(
          res.interrupt_status,
          detail.seat_key,
          locale,
          res.delivery_mode,
          res.fallback_reason,
        ),
      );
      onWorkersChanged?.();
      void fetchSnapshot(undefined, true);
    } catch (err) {
      if (!mountedRef.current) return;
      setErrorAlert(errorText(err));
    } finally {
      if (mountedRef.current) setSendingMode(null);
    }
  };

  const cachePct = detail.total_input_tokens > 0 ? formatCacheHitPercent(detail.cache_hit_ratio) : null;
  const transportLabel =
    detail.transport_mode === "duplex_chat"
      ? tx("双工 Chat", "Duplex Chat")
      : tx("逐轮回退", "Per-turn");

  const systemPrompt = typeof detail.system_prompt === "string" ? detail.system_prompt : null;
  const hasSystemPrompt = Boolean(systemPrompt && systemPrompt.length > 0);
  const systemPromptChars = systemPrompt ? systemPrompt.length : 0;
  const systemPromptLines = systemPrompt ? systemPrompt.replace(/\n$/, "").split(/\r?\n/).length : 0;

  const handleCopySystemPrompt = useCallback(async () => {
    if (!systemPrompt) return;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(systemPrompt);
      } else {
        const ta = document.createElement("textarea");
        ta.value = systemPrompt;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      if (!mountedRef.current) return;
      setSystemPromptCopied(true);
      if (copyTimerRef.current !== null) clearTimeout(copyTimerRef.current);
      copyTimerRef.current = setTimeout(() => {
        if (mountedRef.current) setSystemPromptCopied(false);
        copyTimerRef.current = null;
      }, 1800);
    } catch {
      // Clipboard unavailable or denied — fail quietly without disrupting drawer
    }
  }, [systemPrompt]);

  return (
    <section
      data-live-worker-panel={detail.dispatch_id}
      aria-label={tx(`活 Worker 面板 ${detail.seat_key}`, `Live Worker panel ${detail.seat_key}`)}
      className={cn("flex h-full min-h-0 flex-1 flex-col bg-background text-foreground", className)}
    >
      {/* Header */}
      <header className="shrink-0 space-y-2 border-b border-border/70 bg-card/60 px-4 py-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            {onBack && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={onBack}
                aria-label={tx("返回主对话", "Back to conversation")}
                className="h-7 gap-1 px-2 text-xs text-muted-foreground hover:text-foreground pointer-coarse:h-11"
              >
                <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{tx("对话", "Thread")}</span>
              </Button>
            )}
            <Badge
              variant="default"
              data-live-worker-seat-badge=""
              className="gap-1 font-mono text-xs"
            >
              <Cpu className="h-3 w-3 shrink-0" aria-hidden="true" />
              <span>{detail.seat_key}</span>
            </Badge>

            {detail.role_kind === "review" ? (
              <>
                <Badge
                  variant="secondary"
                  data-live-worker-review-badge=""
                  className="gap-1 text-[11px]"
                >
                  <ShieldCheck className="h-3 w-3 shrink-0 text-primary" aria-hidden="true" />
                  <span>
                    {detail.review_mode === "async"
                      ? tx("异步跟审", "Async Shadow")
                      : tx("按需评审", "On-Demand Review")}
                  </span>
                </Badge>
                {detail.review_verdict && (
                  <Badge
                    variant={liveWorkerVerdictVariant(detail.review_verdict)}
                    data-live-worker-verdict={detail.review_verdict}
                    className="text-[11px]"
                  >
                    {liveWorkerVerdictLabel(detail.review_verdict, locale)}
                  </Badge>
                )}
              </>
            ) : detail.role_key && detail.role_key !== detail.seat_key ? (
              <Badge variant="outline" className="text-[11px]">
                {detail.role_key}
              </Badge>
            ) : null}

            <Badge
              variant={liveWorkerStateBadgeVariant(detail.state)}
              data-live-worker-state={detail.state}
              className="gap-1.5 text-[11px]"
            >
              <LiveWorkerStateIndicator state={detail.state} />
              <span>{liveWorkerStateLabel(detail.state, locale)}</span>
            </Badge>
          </div>

          <div className="flex shrink-0 flex-wrap items-center gap-1.5">
            <Badge variant="outline" className="text-[11px]">
              {transportLabel}
            </Badge>
            <span className="rounded-md bg-muted/70 px-1.5 py-0.5 text-[11px] tabular-nums text-muted-foreground">
              {tx(`${detail.turn_count} 轮`, `${detail.turn_count} turns`)}
            </span>
            {cachePct !== null && (
              <Badge
                variant="success"
                data-live-worker-cache-badge=""
                title={tx(
                  `缓存命中 ${detail.cached_input_tokens.toLocaleString()} / ${detail.total_input_tokens.toLocaleString()} tokens`,
                  `Cached ${detail.cached_input_tokens.toLocaleString()} / ${detail.total_input_tokens.toLocaleString()} input tokens`,
                )}
                className="font-mono text-[11px] tabular-nums"
              >
                {tx(`缓存 ${cachePct}%`, `Cache ${cachePct}%`)}
              </Badge>
            )}
            <a
              href={historyHref(`live-${detail.dispatch_id}`, taskId)}
              data-live-worker-trace-link=""
              aria-label={tx(`查看 ${detail.seat_key} 执行轨迹`, `Inspect trace for ${detail.seat_key}`)}
              title={tx(
                "查看完整执行轨迹（思考、工具调用、Token 用量与费用）",
                "Inspect full Agent Trace (thinking, tool calls, tokens & cost)",
              )}
              className={cn(
                "inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-border/70 bg-muted/45 px-2 text-[11px] font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground pointer-coarse:h-11",
                FOCUS,
              )}
            >
              <ScrollText className="h-3 w-3 shrink-0" aria-hidden="true" />
              <span>{tx("执行轨迹", "Trace")}</span>
            </a>
            <button
              type="button"
              onClick={() => void fetchSnapshot(undefined, true)}
              disabled={refreshing}
              aria-label={tx("刷新席位状态", "Refresh worker")}
              title={tx("刷新席位状态", "Refresh worker")}
              className={cn(
                "flex h-7 w-7 items-center justify-center rounded-md border border-border/70 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45 pointer-coarse:h-11 pointer-coarse:w-11",
                FOCUS,
              )}
            >
              <RefreshCw
                className={cn("h-3.5 w-3.5", refreshing && "motion-safe:animate-spin")}
                aria-hidden="true"
              />
            </button>
            {canRelease && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                data-live-worker-release=""
                disabled={releasing}
                onClick={() => void handleRelease()}
                className="h-7 gap-1 px-2 text-xs text-destructive hover:text-destructive pointer-coarse:h-11"
              >
                {releasing ? (
                  <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                ) : (
                  <OctagonX className="h-3 w-3" aria-hidden="true" />
                )}
                <span>{tx("释放席位", "Release")}</span>
              </Button>
            )}
          </div>
        </div>

        {detail.title && (
          <p className="truncate text-xs text-muted-foreground" title={detail.title}>
            {detail.title}
          </p>
        )}

        {consensus && (
          <ConsensusStatusBadge consensus={consensus} />
        )}

        {/* Collapsible low-frequency metadata — strictly collapsed by default */}
        <div className="flex flex-wrap items-center justify-between gap-2">
          <button
            type="button"
            data-live-worker-details-toggle=""
            aria-expanded={detailsOpen}
            onClick={() => setDetailsOpen((prev) => !prev)}
            className={cn(
              "inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
              FOCUS,
            )}
          >
            {detailsOpen ? (
              <ChevronDown className="h-3 w-3 shrink-0" aria-hidden="true" />
            ) : (
              <ChevronRight className="h-3 w-3 shrink-0" aria-hidden="true" />
            )}
            <span>{tx("席位元数据与契约", "Seat metadata & charter")}</span>
          </button>
          {typeof reviewEnabled === "boolean" && (
            <LiveWorkerReviewToggle
              taskId={taskId}
              reviewEnabled={reviewEnabled}
              globalReviewEnabled={globalReviewEnabled}
              onReviewChanged={(res) => {
                onReviewChanged?.(res);
                onWorkersChanged?.();
              }}
              onNotice={setStatusNotice}
              onError={setErrorAlert}
            />
          )}
        </div>
        {detailsOpen && (
            <div
              data-live-worker-details=""
              className="mt-1.5 space-y-1.5 rounded-lg border border-border/70 bg-muted/35 p-2.5 text-xs text-muted-foreground"
            >
              {detail.role_charter && (
                <div>
                  <span className="font-medium text-foreground">
                    {tx("职责说明：", "Charter: ")}
                  </span>
                  <span className="[overflow-wrap:anywhere]">{detail.role_charter}</span>
                </div>
              )}
              <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                <div>
                  <span className="font-medium text-foreground">
                    {tx("工作区模式：", "Worktree mode: ")}
                  </span>
                  <span className="font-mono text-[11px]">{detail.worktree_mode}</span>
                </div>
                {detail.work_dir && (
                  <div className="min-w-0 truncate" title={detail.work_dir}>
                    <span className="font-medium text-foreground">
                      {tx("工作目录：", "Work dir: ")}
                    </span>
                    <span className="font-mono text-[11px]">{detail.work_dir}</span>
                  </div>
                )}
                {detail.last_reviewed_sha && (
                  <div>
                    <span className="font-medium text-foreground">
                      {tx("最近评审 SHA：", "Last reviewed SHA: ")}
                    </span>
                    <span className="font-mono text-[11px]">
                      {detail.last_reviewed_sha.slice(0, 12)}
                    </span>
                  </div>
                )}
                {(detail.fast_fix_rounds > 0 || detail.role_kind === "review") && (
                  <div>
                    <span className="font-medium text-foreground">
                      {tx("快修轮次：", "Fast-fix rounds: ")}
                    </span>
                    <span className="tabular-nums">{detail.fast_fix_rounds}</span>
                  </div>
                )}
                {detail.idle_expires_at && (
                  <div>
                    <span className="font-medium text-foreground">
                      {tx("保活过期：", "Idle expires: ")}
                    </span>
                    <span className="tabular-nums">
                      {formatWhen(detail.idle_expires_at, locale)}
                    </span>
                  </div>
                )}
              </div>
              {detail.owned_paths.length > 0 && (
                <div className="flex flex-wrap items-center gap-1">
                  <span className="font-medium text-foreground">
                    {tx("负责路径：", "Owned paths: ")}
                  </span>
                  {detail.owned_paths.map((path) => (
                    <span
                      key={path}
                      className="rounded border border-border/70 bg-background px-1.5 py-0.5 font-mono text-[10px] text-foreground/85"
                    >
                      {path}
                    </span>
                  ))}
                </div>
              )}
              {detail.spec && (
                <div className="space-y-1 pt-1">
                  <div className="font-medium text-foreground">
                    {tx("初始任务指令：", "Initial spec:")}
                  </div>
                  <pre className="max-h-36 overflow-auto whitespace-pre-wrap rounded border border-border/60 bg-background/80 p-2 font-mono text-[11px] text-foreground/85">
                    {detail.spec}
                  </pre>
                </div>
              )}
            </div>
          )}
      </header>

      {/* Dismissible alerts */}
      {errorAlert && (
        <div
          role="alert"
          data-live-worker-error=""
          className="flex shrink-0 items-center justify-between gap-2 border-b border-destructive/30 bg-destructive/10 px-4 py-2 text-xs text-destructive"
        >
          <div className="flex min-w-0 items-center gap-2">
            <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span className="[overflow-wrap:anywhere]">{errorAlert}</span>
          </div>
          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              onClick={() => void fetchSnapshot(undefined, true)}
              className={cn(
                "rounded px-1.5 py-0.5 text-[11px] font-medium underline-offset-2 hover:underline",
                FOCUS,
              )}
            >
              {tx("重试", "Retry")}
            </button>
            <button
              type="button"
              aria-label={tx("关闭错误提示", "Dismiss error")}
              onClick={() => setErrorAlert(null)}
              className={cn(
                "flex h-6 w-6 items-center justify-center rounded hover:bg-destructive/15",
                FOCUS,
              )}
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>
      )}

      {statusNotice && (
        <div
          role="status"
          data-live-worker-notice=""
          className="flex shrink-0 items-center justify-between gap-2 border-b border-primary/25 bg-primary/10 px-4 py-1.5 text-xs text-foreground"
        >
          <span className="[overflow-wrap:anywhere]">{statusNotice}</span>
          <button
            type="button"
            aria-label={tx("关闭状态提示", "Dismiss notice")}
            onClick={() => setStatusNotice(null)}
            className={cn(
              "flex h-6 w-6 shrink-0 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground",
              FOCUS,
            )}
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Main scrollable stream */}
      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-4 py-3">
        {unsupported && (
          <p className="rounded-lg border border-border/70 bg-muted/35 px-3 py-2 text-xs text-muted-foreground">
            {tx(
              "当前服务端版本暂不支持活 Worker 实时读取，已展示最新摘要。",
              "This server version does not support Live Worker detail streaming yet; showing cached summary.",
            )}
          </p>
        )}

        {/* Collapsible Startup System Prompt inspector — collapsed by default */}
        <div
          data-live-worker-system-prompt=""
          className="overflow-hidden rounded-lg border border-border/70 bg-card/55"
        >
          <div className="flex items-center justify-between gap-2 px-2.5 py-1.5">
            <button
              type="button"
              data-live-worker-system-prompt-toggle=""
              aria-expanded={systemPromptOpen}
              onClick={() => setSystemPromptOpen((prev) => !prev)}
              className={cn(
                "flex min-w-0 flex-1 items-center gap-1.5 rounded px-1 py-0.5 text-left text-xs font-medium text-foreground/90 transition-colors hover:bg-accent hover:text-foreground pointer-coarse:min-h-11",
                FOCUS,
              )}
            >
              {systemPromptOpen ? (
                <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
              )}
              <FileText className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
              <span className="truncate">{tx("启动 System Prompt", "Startup System Prompt")}</span>
              {hasSystemPrompt && (
                <span
                  data-live-worker-system-prompt-badge=""
                  className="shrink-0 rounded bg-muted/80 px-1.5 py-0.5 font-mono text-[10px] font-normal tabular-nums text-muted-foreground"
                >
                  {tx(
                    `${systemPromptChars.toLocaleString("zh-CN")} 字符 · ${systemPromptLines.toLocaleString("zh-CN")} 行`,
                    `${systemPromptChars.toLocaleString("en-US")} chars · ${systemPromptLines.toLocaleString("en-US")} lines`,
                  )}
                </span>
              )}
            </button>
            {hasSystemPrompt && (
              <button
                type="button"
                data-live-worker-system-prompt-copy=""
                onClick={(event) => {
                  event.stopPropagation();
                  void handleCopySystemPrompt();
                }}
                aria-label={tx("复制启动 System Prompt", "Copy startup system prompt")}
                className={cn(
                  "inline-flex h-6 shrink-0 items-center gap-1 rounded-md border border-border/70 bg-background/80 px-2 text-[11px] font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground pointer-coarse:min-h-11 pointer-coarse:px-3",
                  FOCUS,
                )}
              >
                {systemPromptCopied ? (
                  <>
                    <Check className="h-3 w-3 text-success" aria-hidden="true" />
                    <span className="text-success">{tx("已复制", "Copied")}</span>
                  </>
                ) : (
                  <>
                    <Copy className="h-3 w-3" aria-hidden="true" />
                    <span>{tx("复制", "Copy")}</span>
                  </>
                )}
              </button>
            )}
          </div>
          {systemPromptOpen && (
            hasSystemPrompt ? (
              <pre
                data-live-worker-system-prompt-text=""
                className="max-h-80 overflow-auto whitespace-pre-wrap break-words border-t border-border/60 bg-background/85 p-3 font-mono text-xs leading-relaxed text-foreground/90"
              >
                {systemPrompt}
              </pre>
            ) : loading && detail.system_prompt === undefined ? (
              <div className="flex items-center gap-1.5 border-t border-border/60 px-3 py-2.5 text-xs text-muted-foreground">
                <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                <span>{tx("正在加载启动 System Prompt…", "Loading startup system prompt…")}</span>
              </div>
            ) : (
              <div
                data-live-worker-system-prompt-empty=""
                className="border-t border-border/60 px-3 py-2.5 text-xs text-muted-foreground"
              >
                {tx("暂无启动 System Prompt 记录", "No startup system prompt recorded")}
              </div>
            )
          )}
        </div>

        {detail.files_modified.length > 0 && (
          <div data-live-worker-files="" className="space-y-1">
            <div className="flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground">
              <FileCode2 className="h-3.5 w-3.5" aria-hidden="true" />
              <span>
                {tx(
                  `已改动文件 (${detail.files_modified.length})`,
                  `Modified files (${detail.files_modified.length})`,
                )}
              </span>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {detail.files_modified.map((file) => (
                <span
                  key={file}
                  className="rounded-md border border-border/70 bg-card px-2 py-0.5 font-mono text-[11px] text-foreground/90"
                >
                  {file}
                </span>
              ))}
            </div>
          </div>
        )}

        {detail.last_summary && (
          <div className="rounded-lg border border-border/70 bg-card/70 px-3 py-2 text-xs text-foreground">
            <div className="mb-1 text-[11px] font-medium text-muted-foreground">
              {tx("最新进展摘要", "Latest summary")}
            </div>
            <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{detail.last_summary}</p>
          </div>
        )}

        {/* Compact real-time tool-call timeline */}
        <LiveWorkerToolTimeline events={events} locale={locale} />

        {/* Live events */}
        <div data-live-worker-events="" className="space-y-2">
          <div className="flex items-center justify-between text-[11px] font-medium text-muted-foreground">
            <span className="inline-flex items-center gap-1.5">
              <Terminal className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{tx("实时事件流", "Live activity stream")}</span>
            </span>
            {events.length > 0 && (
              <span className="tabular-nums">
                {tx(`${events.length} 条`, `${events.length} events`)}
              </span>
            )}
          </div>

          {loading && events.length === 0 ? (
            <div className="flex items-center gap-2 py-4 text-xs text-muted-foreground">
              <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
              <span>{tx("正在加载席位动态…", "Loading live events…")}</span>
            </div>
          ) : events.length === 0 ? (
            <div className="rounded-lg border border-dashed border-border/70 px-3 py-4 text-center text-xs text-muted-foreground">
              {tx("暂无实时事件记录。", "No live events recorded yet.")}
            </div>
          ) : (
            <ol className="space-y-1.5">
              {events.map((ev) => {
                const meta = eventKindMeta(ev.kind, locale);
                return (
                  <li
                    key={`${ev.seq}-${ev.kind}`}
                    data-live-worker-event={ev.kind}
                    className={cn(
                      "rounded-lg border border-border/70 px-3 py-2 text-xs",
                      ev.kind === "error"
                        ? "border-destructive/35 bg-destructive/5"
                        : ev.kind === "steer" || ev.kind === "interrupt"
                          ? "border-primary/30 bg-primary/5"
                          : "bg-card/55",
                    )}
                  >
                    <div className="mb-1 flex items-center justify-between gap-2">
                      <div className="flex items-center gap-1.5">
                        {ev.kind === "tool" && (
                          ev.metadata?.running === true ? (
                            <Loader2 className="h-3 w-3 text-primary motion-safe:animate-spin" aria-hidden="true" />
                          ) : (
                            <Wrench className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
                          )
                        )}
                        {ev.kind === "thinking" && (
                          <Brain className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
                        )}
                        <Badge variant={meta.variant} className="h-4 px-1.5 text-[10px]">
                          {meta.label}
                        </Badge>
                      </div>
                      <span className="font-mono text-[10px] tabular-nums text-muted-foreground">
                        {formatClock(ev.created_at, locale)}
                      </span>
                    </div>
                    {ev.kind === "thinking" ? (
                      <details className="text-muted-foreground">
                        <summary className="cursor-pointer truncate font-mono text-[11px] hover:text-foreground">
                          {ev.text.split(/\r?\n/).filter((line) => line.trim()).slice(-1)[0] || ev.text}
                        </summary>
                        <p className="mt-1 max-h-40 overflow-y-auto whitespace-pre-wrap font-mono text-[11px] [overflow-wrap:anywhere]">
                          {ev.text}
                        </p>
                      </details>
                    ) : (
                      <p className="whitespace-pre-wrap text-foreground/90 [overflow-wrap:anywhere]">
                        {ev.text}
                      </p>
                    )}
                  </li>
                );
              })}
            </ol>
          )}
        </div>

        {/* Peer room messages */}
        {roomMessages.length > 0 && (
          <div data-live-worker-room-messages="" className="space-y-2">
            <div className="flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground">
              <MessagesSquare className="h-3.5 w-3.5" aria-hidden="true" />
              <span>
                {tx(
                  `同伴协作室消息 (${roomMessages.length})`,
                  `Peer room messages (${roomMessages.length})`,
                )}
              </span>
            </div>
            <ul className="space-y-1.5">
              {roomMessages.map((msg) => (
                <li
                  key={msg.id}
                  className="rounded-lg border border-border/70 bg-muted/30 px-3 py-2 text-xs"
                >
                  <div className="mb-1 flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5">
                      <span className="font-mono text-[11px] font-medium text-primary">
                        {msg.sender_seat}
                      </span>
                      <Badge variant="outline" className="h-4 px-1.5 text-[10px]">
                        {roomMessageKindLabel(msg.kind, locale)}
                      </Badge>
                    </div>
                    <span className="font-mono text-[10px] tabular-nums text-muted-foreground">
                      {formatClock(msg.created_at, locale)}
                    </span>
                  </div>
                  <p className="whitespace-pre-wrap text-foreground/90 [overflow-wrap:anywhere]">
                    {msg.body}
                  </p>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>

      {/* Operator intervention composer */}
      <footer className="shrink-0 border-t border-border/70 bg-card/55 px-4 py-2.5">
        <div className="space-y-2">
          <textarea
            value={draft}
            disabled={sendingMode !== null || releasing}
            rows={2}
            aria-label={tx("向席位发送指令", "Send instruction to worker")}
            placeholder={tx(
              `直接向 ${detail.seat_key} 发送追改建议或指令… (⌘/Ctrl+Enter 发送)`,
              `Send follow-up or steering instruction directly to ${detail.seat_key}… (⌘/Ctrl+Enter)`,
            )}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if ((event.metaKey || event.ctrlKey) && event.key === "Enter" && canSend) {
                event.preventDefault();
                void handleSend(deliveryPreference);
              }
            }}
            className={cn(
              "w-full resize-none rounded-lg border border-input bg-background px-3 py-2 text-xs text-foreground placeholder:text-muted-foreground/75 pointer-coarse:text-base",
              FOCUS,
            )}
          />
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <div
                role="group"
                aria-label={tx("指令投递方式", "Instruction delivery mode")}
                className="inline-flex rounded-md border border-border bg-background p-0.5"
              >
                <button
                  type="button"
                  data-live-worker-delivery-toggle="steer"
                  aria-pressed={deliveryPreference === "steer"}
                  onClick={() => setDeliveryPreference("steer")}
                  className={cn(
                    "inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] transition-colors",
                    deliveryPreference === "steer"
                      ? "bg-primary/15 font-medium text-primary"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  <Zap className="h-3 w-3" aria-hidden="true" />
                  <span>{tx("实时纠偏", "Steer")}</span>
                </button>
                <button
                  type="button"
                  data-live-worker-delivery-toggle="queue"
                  aria-pressed={deliveryPreference === "queue"}
                  onClick={() => setDeliveryPreference("queue")}
                  className={cn(
                    "inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] transition-colors",
                    deliveryPreference === "queue"
                      ? "bg-primary/15 font-medium text-primary"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  <span>{tx("排队", "Queue")}</span>
                </button>
              </div>
              <span className="text-[11px] text-muted-foreground">
                {isWorking
                  ? tx(
                      "席位正在运行：可实时纠偏、排队或打断转向。",
                      "Seat is working: steer mid-turn, queue, or interrupt.",
                    )
                  : tx(
                      "发送指令将直接投递至当前席位并续接上下文。",
                      "Sending delivers directly to this seat and resumes its context.",
                    )}
              </span>
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-1.5">
              <Button
                type="button"
                variant="outline"
                size="sm"
                data-live-worker-interrupt=""
                disabled={!canInterrupt}
                title={
                  isWorking
                    ? tx("立即打断当前轮次并转向新指令", "Interrupt current turn and redirect")
                    : tx("仅在席位工作中可打断", "Only available while seat is working")
                }
                onClick={() => void handleSend("interrupt")}
                className="h-8 gap-1.5 px-2.5 text-xs pointer-coarse:h-11"
              >
                {sendingMode === "interrupt" ? (
                  <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
                ) : (
                  <Zap className="h-3.5 w-3.5 text-warning" aria-hidden="true" />
                )}
                <span>{tx("打断并转向", "Interrupt & Redirect")}</span>
              </Button>
              <Button
                type="button"
                size="sm"
                data-live-worker-steer=""
                disabled={!canSend}
                onClick={() => void handleSend(deliveryPreference)}
                className="h-8 gap-1.5 px-3 text-xs pointer-coarse:h-11"
              >
                {sendingMode === "steer" || sendingMode === "queue" ? (
                  <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
                ) : (
                  <Send className="h-3.5 w-3.5" aria-hidden="true" />
                )}
                <span>
                  {deliveryPreference === "queue"
                    ? tx("排队发送", "Queue")
                    : tx("发送 / 追改", "Send / Steer")}
                </span>
              </Button>
            </div>
          </div>
        </div>
      </footer>
    </section>
  );
}
