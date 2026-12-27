import { Fragment, memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { GitFork } from "lucide-react";
import { Markdown, type MarkdownArtifactRef } from "@/components/markdown";
import { InlineVisualCard } from "@/components/inline-visual-card";
import { VirtualizedFeedList } from "@/components/virtualized-feed";
import {
  WorkDelegationCapsules,
  extractDelegationCapsules,
} from "@/components/work-delegation-capsule";
import { WorkRouteCapsules } from "@/components/work-route-capsule";
import { parseRouteCapsuleBlocks } from "@/lib/api-session-routing";
import { Button } from "@/components/ui/button";
import { fetchTaskActivityWindow, isActiveTask, streamTaskActivity, type ActivityEvent, type TaskDetail, type UserGate } from "@/lib/api";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
import type { ArtifactVersion } from "@/lib/artifacts";
import { formatWhen, noteWorkActivity } from "@/lib/work";
import { gateAnchor, isGateShown } from "@/lib/gates";
import { cn } from "@/lib/utils";
import type { SteerState } from "@/lib/composer";
import type { WorkIdentity, WorkPaneMessage } from "./work-conversation";
import { useWorkConversationStore, workConversationKey } from "@/lib/use-work-conversation-state";
import { WorkNow } from "./work-now";

/** Presentation records only. The task-thread adapter owns decoding server events. */
export type WorkFeedRecord =
  | { source: "tool"; id: string; created_at?: string; name: string; args?: unknown; result?: unknown; isError?: boolean }
  | { source: "task-event"; id: string; created_at?: string; kind: string; text: string; code?: string[] };

export type WorkFeedRow = { key: string; time: number } & (
  | { source: "message"; id: string; message: WorkPaneMessage }
  | { source: "activity"; id: number; activity: ActivityEvent }
  | { source: "gates"; id: string }
  | WorkFeedRecord
);
const SOURCE_ORDER = { message: 0, activity: 1, "task-event": 2, tool: 3, gates: 4 };
const timestamp = (iso?: string | null) => {
  const value = Date.parse(iso ?? "");
  return Number.isFinite(value) ? value : Infinity;
};
const bySeq = (events: ActivityEvent[]) => [...new Map(events.map(event => [event.seq, event])).values()];
const text = (value: unknown) => typeof value === "string" ? value : JSON.stringify(value, null, 2);

function toolSemanticBadge(name: string, args: unknown, result: unknown): {
  tag?: string;
  stats?: string;
  preview?: string;
} {
  let obj: Record<string, unknown> | null = null;
  if (args && typeof args === "object" && !Array.isArray(args)) {
    obj = args as Record<string, unknown>;
  } else if (typeof args === "string" && args.trim().startsWith("{")) {
    try {
      const parsed = JSON.parse(args);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) obj = parsed as Record<string, unknown>;
    } catch {
      // Non-JSON string args stay raw inside details.
    }
  }
  const lower = name.toLowerCase();
  if (obj) {
    const filePath = typeof obj.file_path === "string" ? obj.file_path
      : typeof obj.path === "string" ? obj.path : undefined;
    if (filePath) {
      const oldStr = typeof obj.old_string === "string" ? obj.old_string : undefined;
      const newStr = typeof obj.new_string === "string" ? obj.new_string
        : typeof obj.content === "string" ? obj.content : undefined;
      let stats: string | undefined;
      if (oldStr !== undefined || newStr !== undefined) {
        const adds = newStr ? newStr.split(/\r?\n/).length : 0;
        const dels = oldStr ? oldStr.split(/\r?\n/).length : 0;
        stats = `+${adds} -${dels}`;
      }
      return { tag: filePath, stats };
    }
    const cmd = typeof obj.command === "string" ? obj.command : undefined;
    if (cmd || lower.includes("bash") || lower.includes("shell") || lower.includes("command")) {
      const oneLine = (cmd ?? "").replace(/\s+/g, " ").trim();
      const rawRes = typeof result === "string" ? result : "";
      const previewLines = rawRes ? rawRes.split(/\r?\n/).filter(Boolean).slice(0, 3).join("\n") : undefined;
      return {
        tag: oneLine ? `$ ${oneLine.length > 72 ? `${oneLine.slice(0, 72)}…` : oneLine}` : undefined,
        preview: previewLines && previewLines.length > 0 ? previewLines : undefined,
      };
    }
  }
  return {};
}

/** A step boundary the default view keeps. Progress polls ("进度更新: n/m 完成") do not match. */
export const isStepMilestone = (summary: string | null | undefined) =>
  /\b(?:started|finished|failed|dispatched)\b/i.test(summary ?? "");

const phaseSummary = (event: ActivityEvent) => event.summary ?? "";

type FeedDisplay =
  | { kind: "item"; row: WorkFeedRow }
  | { kind: "phases"; seqs: number[]; shown: ActivityEvent[]; latest: ActivityEvent };

/** The key a phase run first showed. Later pages and live phases keep it, so an open row stays open. */
function phaseRunAnchor(seqs: number[], memory: Map<number, number>): number {
  const present = new Set(seqs);
  let anchor: number | undefined;
  for (const seq of seqs) {
    const known = memory.get(seq);
    if (known !== undefined && present.has(known)) {
      anchor = known;
      break;
    }
  }
  if (anchor === undefined) anchor = seqs[0];
  for (const seq of seqs) {
    if (!memory.has(seq)) memory.set(seq, anchor);
  }
  return anchor;
}

/** The page leaves a fixed slot for this block. Without that slot, the block stays with the feed.
 * Children mount only after the slot is known, so a gate thread is not opened twice. */
function PlaceNow({ children }: { children: ReactNode }) {
  const [slot, setSlot] = useState<HTMLElement | null | undefined>(undefined);
  useLayoutEffect(() => {
    const next = document.querySelector<HTMLElement>("[data-work-now]");
    setSlot(current => current === next ? current : next);
  });
  if (slot === undefined) return null;
  const frame = (
    <div className={slot
      ? "bg-background max-[800px]:static"
      : "sticky top-0 z-10 border-b border-border bg-background max-[800px]:static"}>
      {children}
    </div>
  );
  if (slot) return createPortal(frame, slot);
  return frame;
}

const activityRow = (event: ActivityEvent): WorkFeedRow => ({
  source: "activity", id: event.seq, key: `activity:${event.seq}`, time: timestamp(event.created_at), activity: event,
});

/** Task events that must never be hidden behind the collapsed details toggle. */
const CRITICAL_TASK_EVENT_KINDS = new Set([
  "refused",
  "sandbox_denial",
  "queued",
  "error",
  "ref_report",
  "model_switch_rejected",
  "unreadable",
  "gate",
  "approval",
]);
const DESTRUCTIVE_TASK_EVENT_KINDS = new Set([
  "refused",
  "sandbox_denial",
  "error",
  "model_switch_rejected",
  "unreadable",
]);

const isCriticalTaskEvent = (kind: string) =>
  CRITICAL_TASK_EVENT_KINDS.has(kind) || /(?:^|[._-])(?:gate|approval)(?:$|[._-])/.test(kind);

const isCriticalActivity = (kind: string) =>
  kind === "error" || CRITICAL_TASK_EVENT_KINDS.has(kind) || /(?:^|[._-])(?:gate|approval)(?:$|[._-])/.test(kind);

/** Routine activity, successful tool calls and non-critical task events stay behind the toggle.
 * Critical failures, blocks, denials, queues, ref reports, errors and gate/approval events stay visible. */
const isDetailRow = (row: WorkFeedRow) => {
  if (row.source === "tool") return !row.isError;
  if (row.source === "task-event") return !isCriticalTaskEvent(row.kind);
  if (row.source !== "activity" || row.activity.kind === "phase" || isCriticalActivity(row.activity.kind)) return false;
  return !isStepMilestone(row.activity.summary);
};

/** Consecutive phases become one row. An identical summary is kept once; its newest time is the title. */
function foldPhaseRun(run: ActivityEvent[], out: FeedDisplay[]) {
  let segment: ActivityEvent[] = [];
  const flush = () => {
    if (!segment.length) return;
    const shown: ActivityEvent[] = [];
    for (let i = 0; i < segment.length; i += 1) {
      if (i > 0 && phaseSummary(segment[i]) === phaseSummary(segment[i - 1])) continue;
      shown.push(segment[i]);
    }
    out.push({ kind: "phases", seqs: segment.map((event) => event.seq), shown, latest: segment[segment.length - 1] });
    segment = [];
  };
  for (let i = 0; i < run.length; i += 1) {
    const event = run[i];
    // The same sentence as the previous phase is not another card, including a repeated step line.
    if (i > 0 && phaseSummary(event) === phaseSummary(run[i - 1])) {
      if (segment.length) segment.push(event);
      else {
        const last = out[out.length - 1];
        if (last?.kind === "item" && last.row.source === "activity") {
          last.row = { ...last.row, activity: { ...last.row.activity, created_at: event.created_at } };
        }
      }
      continue;
    }
    if (isStepMilestone(event.summary)) {
      flush();
      out.push({ kind: "item", row: activityRow(event) });
      continue;
    }
    segment.push(event);
  }
  flush();
}

/**
 * Phase runs fold across rows this view does not draw.
 * While "显示全部活动" is off, a tool call, task event or other detail row stays hidden and does not split the run.
 * A row that is drawn — a message, an error, a step line, or any of those details once the toggle is on — ends the run.
 * Gate rows are drawn in the "现在" block, not here, so they never split a run.
 */
export function displayFeed(rows: WorkFeedRow[], showAll: boolean): FeedDisplay[] {
  const out: FeedDisplay[] = [];
  let run: ActivityEvent[] = [];
  const flush = () => {
    if (!run.length) return;
    foldPhaseRun(run, out);
    run = [];
  };
  for (const row of rows) {
    if (row.source === "activity" && row.activity.kind === "phase") {
      run.push(row.activity);
      continue;
    }
    if (row.source === "gates" || (!showAll && isDetailRow(row))) continue;
    flush();
    out.push({ kind: "item", row });
  }
  flush();
  return out;
}

/** Right-column summaries locate the existing editor; they never mount a second gate. */
export function openWorkGate(step: string, scope: ParentNode = document): boolean {
  const anchor = [...scope.querySelectorAll<HTMLElement>("[id]")].find(node => node.id === gateAnchor(step));
  if (!anchor) return false;
  const hiddenWrap = anchor.closest<HTMLElement>("[data-now-gates-wrap]");
  if (hiddenWrap?.classList.contains("hidden")) {
    const toggle = hiddenWrap.closest("[data-now]")?.querySelector<HTMLButtonElement>('[data-now-resolved-gates][aria-expanded="false"]');
    toggle?.click();
    hiddenWrap.classList.remove("hidden");
  }
  if (anchor instanceof HTMLDetailsElement) anchor.open = true;
  anchor.scrollIntoView?.({ block: "nearest" });
  const target = anchor.querySelector<HTMLElement>("textarea") ?? anchor.querySelector<HTMLElement>("summary, h2") ?? anchor;
  if (target.tagName === "H2") target.tabIndex = -1;
  target.focus();
  return true;
}

const WORK_STEER_LABELS: Record<SteerState, string> = {
  merging: "并入中…",
  merged: "已并入本轮",
  queued: "排队中",
  disconnected: "连接中断，未确认是否回答；没看到回答请重发",
};

export interface WorkMessageRowProps {
  message: WorkPaneMessage;
  onFork?: (message: WorkPaneMessage) => void;
  onOpenArtifact?: (artifact: MarkdownArtifactRef) => void;
  messageArtifacts?: ArtifactVersion[];
  inlineVisualsEnabled?: boolean;
}

export const WorkMessageRow = memo(
  function WorkMessageRow({
    message,
    onFork,
    onOpenArtifact,
    messageArtifacts,
    inlineVisualsEnabled = false,
  }: WorkMessageRowProps) {
    const known = message.role === "user" || message.role === "assistant";
    const showFork = Boolean(onFork && known && !message.streaming);
    const routeParsed =
      message.role === "assistant" && !message.streaming
        ? parseRouteCapsuleBlocks(message.content)
        : null;
    const contentWithoutRoutes = routeParsed ? routeParsed.prose : message.content;
    const routeBlocks = routeParsed ? routeParsed.blocks : [];
    const extracted =
      message.role === "assistant" && !message.streaming
        ? extractDelegationCapsules(contentWithoutRoutes)
        : null;
    const assistantBody = extracted ? extracted.prose : contentWithoutRoutes;
    const assistantCapsules = extracted ? extracted.capsules : [];
    return (
      <div data-message-id={message.id} data-role={message.role} data-steer-state={message.steerState}
        className={cn("group flex flex-col", message.role === "user" ? "items-end" : "items-start")}>
        <div className={cn(
          "min-w-0 text-sm leading-relaxed [overflow-wrap:anywhere]",
          message.role === "user"
            ? "max-w-[82%] rounded-2xl bg-muted/70 px-4 py-2.5 text-foreground"
            : known
              ? "w-full py-1 text-foreground"
              : "text-xs text-muted-foreground",
        )}>
          {message.role === "assistant" ? (
            <>
              {assistantBody && (
                <Markdown
                  onOpenArtifact={onOpenArtifact}
                  messageArtifacts={messageArtifacts}
                  inlineVisualsEnabled={inlineVisualsEnabled}
                >
                  {assistantBody}
                </Markdown>
              )}
              {inlineVisualsEnabled && message.inlineVisuals && message.inlineVisuals.length > 0 && (
                <div className="space-y-2">
                  {message.inlineVisuals.map((visual) => (
                    <InlineVisualCard
                      key={visual.visualId}
                      spec={visual}
                      onOpenArtifact={onOpenArtifact}
                    />
                  ))}
                </div>
              )}
              <WorkDelegationCapsules capsules={assistantCapsules} />
              <WorkRouteCapsules blocks={routeBlocks} />
            </>
          ) : <p className="whitespace-pre-wrap">{message.content}</p>}
          {message.steerState && (
            <p role="status" className={cn("mt-1.5 text-xs",
              message.steerState === "disconnected" ? "text-destructive" : "text-muted-foreground")}>
              {WORK_STEER_LABELS[message.steerState]}
            </p>
          )}
          {message.outcome === "stopped" && <p className="mt-1.5 text-xs text-muted-foreground">已停止</p>}
        </div>
        {showFork && (
          <div className="mt-1 flex items-center opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
            <button
              type="button"
              onClick={() => onFork?.(message)}
              aria-label="分叉会话"
              title="从此消息分叉新会话"
              className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <GitFork className="h-3 w-3" aria-hidden="true" />
              <span>分叉会话</span>
            </button>
          </div>
        )}
      </div>
    );
  },
  (prev, next) =>
    prev.message.id === next.message.id
    && prev.message.role === next.message.role
    && prev.message.content === next.message.content
    && prev.message.streaming === next.message.streaming
    && prev.message.outcome === next.message.outcome
    && prev.message.steerState === next.message.steerState
    && prev.onFork === next.onFork
    && prev.onOpenArtifact === next.onOpenArtifact
    && prev.messageArtifacts === next.messageArtifacts
    && prev.inlineVisualsEnabled === next.inlineVisualsEnabled
    && prev.message.inlineVisuals === next.message.inlineVisuals,
);

/** Work's single time-ordered stream. It shares the page's detail and owns only activity reads. */
export function WorkSinceAway() {
  return <p role="separator" className="my-3 border-t border-border pt-2 text-center text-xs text-muted-foreground">你离开之后</p>;
}

export function WorkActivityFeed({ identity, messages, task, onGateChanged, liveWorkers, records = [], dividerBefore, onOpenArtifact, artifactsByMessage, inlineVisualsEnabled = false, scrollElement = null }: {
  identity: WorkIdentity;
  messages: WorkPaneMessage[];
  task?: TaskDetail;
  onGateChanged?: (gate: UserGate) => void;
  liveWorkers?: LiveWorkerSummary[];
  records?: WorkFeedRecord[];
  dividerBefore?: string | null;
  onOpenArtifact?: (artifact: MarkdownArtifactRef) => void;
  artifactsByMessage?: Map<string, ArtifactVersion[]>;
  inlineVisualsEnabled?: boolean;
  scrollElement?: HTMLDivElement | null;
}) {
  const store = useWorkConversationStore();
  const cacheKey = workConversationKey(identity);
  const cached = store.cached(cacheKey);
  const owner = identity.kind === "manager" ? `manager:${identity.sessionId ?? ""}` : `${identity.kind}:${identity.taskId}`;
  const taskId = identity.kind === "manager" ? "" : identity.taskId;
  const shared = task?.task_id === taskId ? task : undefined;
  const active = !!shared && isActiveTask(shared);
  const current = useRef(owner);
  current.current = owner;
  const [retry, setRetry] = useState(0);
  const [state, setState] = useState({ owner, events: cached?.activity ?? [] as ActivityEvent[], loading: true, earlier: false,
    hasMore: cached?.hasMore ?? false, error: "" as "" | "latest" | "earlier" | "live" });
  const loaded = useRef(state);
  loaded.current = state;
  const earlierRequest = useRef<(() => void) | null>(null);
  useEffect(() => {
    if (state.owner === owner && !state.loading) store.cache(cacheKey, { activity: state.events, hasMore: state.hasMore });
  }, [state, owner, store, cacheKey]);

  useEffect(() => {
    if (!taskId) return;
    const ctrl = new AbortController();
    let stop: (() => void) | undefined;
    let paging = false;
    const previous = loaded.current.owner === owner ? loaded.current : undefined;
    let earliest = previous?.events.length ? Math.min(...previous.events.map(event => event.seq)) : undefined;
    const valid = () => !ctrl.signal.aborted && current.current === owner;
    setState({ owner, events: previous?.events ?? [], loading: true, earlier: false, hasMore: previous?.hasMore ?? false, error: "" });
    const readEarlier = async () => {
      if (paging || earliest === undefined || !valid()) return;
      paging = true;
      setState(value => ({ ...value, earlier: true, error: "" }));
      try {
        const window = await fetchTaskActivityWindow(taskId, earliest, ctrl.signal);
        if (!valid()) return;
        const events = window.events.filter(event => event.task_id === taskId);
        if (events.length) earliest = Math.min(earliest, ...events.map(event => event.seq));
        setState(value => ({ ...value, events: bySeq([...events, ...value.events]), hasMore: window.hasMore, earlier: false }));
      } catch {
        if (valid()) setState(value => ({ ...value, earlier: false, error: "earlier" }));
      } finally { paging = false; }
    };
    earlierRequest.current = () => { void readEarlier(); };
    void (async () => {
      try {
        const window = await fetchTaskActivityWindow(taskId, undefined, ctrl.signal);
        if (!valid()) return;
        const events = bySeq(window.events.filter(event => event.task_id === taskId));
        if (events.length) earliest = Math.min(earliest ?? Infinity, ...events.map(event => event.seq));
        setState(value => ({ owner, events: bySeq([...value.events, ...events]),
          hasMore: Math.min(...value.events.map(event => event.seq)) < Math.min(...events.map(event => event.seq))
            ? value.hasMore : window.hasMore,
          loading: false, earlier: false, error: "" }));
        if (!active) return;
        // The cursor belongs to this result, never to the render that started the read.
        const cursor = Math.max(0, ...events.map(event => event.seq));
        stop = streamTaskActivity(taskId, cursor, event => {
          if (!valid() || event.task_id !== taskId) return;
          noteWorkActivity(taskId, event.seq);
          setState(value => ({ ...value, events: bySeq([...value.events, event]) }));
        }, () => {
          if (valid()) setState(value => ({ ...value, error: "live" }));
        });
      } catch {
        if (valid()) setState(value => ({ ...value, loading: false, error: "latest" }));
      }
    })();
    return () => { ctrl.abort(); stop?.(); earlierRequest.current = null; };
  }, [owner, taskId, active, retry]);

  const view = state.owner === owner ? state : { events: [], loading: true, earlier: false, hasMore: false, error: "" };
  const rows = useMemo<WorkFeedRow[]>(() => {
    const next: WorkFeedRow[] = [...new Map(messages.map(message => [message.id, message])).values()]
      .map(message => ({ source: "message", id: message.id, key: `message:${message.id}`, time: timestamp(message.created_at), message }));
    for (const activity of view.events) next.push({ source: "activity", id: activity.seq, key: `activity:${activity.seq}`,
      time: timestamp(activity.created_at), activity });
    const merged = new Map<string, WorkFeedRecord>();
    for (const record of records) {
      const key = `${record.source}:${record.id}`;
      const previous = merged.get(key);
      merged.set(key, { ...previous, ...record, created_at: previous?.created_at ?? record.created_at } as WorkFeedRecord);
    }
    for (const [key, record] of merged) next.push({ ...record, key, time: timestamp(record.created_at) });
    const gates = shared?.gates?.filter(isGateShown) ?? [];
    if (gates.length && onGateChanged) next.push({ source: "gates", id: taskId, key: `gates:${taskId}`,
      time: Math.max(...gates.map(gate => timestamp(gate.opened_at))) });
    next.sort((a, b) => (a.time === b.time ? 0 : a.time < b.time ? -1 : 1)
      || SOURCE_ORDER[a.source] - SOURCE_ORDER[b.source]
      || (typeof a.id === "number" && typeof b.id === "number" ? a.id - b.id : a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
    return next;
  }, [messages, view.events, records, shared?.gates, onGateChanged, taskId]);

  const [showAll, setShowAll] = useState(false);
  const phaseKeys = useRef(new Map<number, number>());
  const phaseOwner = useRef(owner);
  if (phaseOwner.current !== owner) {
    phaseOwner.current = owner;
    phaseKeys.current.clear();
  }
  const shown = useMemo(() => displayFeed(rows, showAll), [rows, showAll]);
  const getEntryKey = useCallback(
    (entry: FeedDisplay) => (entry.kind === "phases" ? `activity:${phaseRunAnchor(entry.seqs, phaseKeys.current)}` : entry.row.key),
    [],
  );
  const activityBody = (activity: ActivityEvent, phase: boolean) => (
    <p className="px-3 pb-2 whitespace-pre-wrap [overflow-wrap:anywhere]">
      {activity.kind} · {activity.worker || "系统"} · {formatWhen(activity.created_at)}
      {phase && `\n${activity.summary}`}
      {activity.detail && `\n${activity.detail}`}
    </p>
  );

  const renderEntry = (entry: FeedDisplay) => {
    if (entry.kind === "phases") {
      const key = `activity:${phaseRunAnchor(entry.seqs, phaseKeys.current)}`;
      return <div key={key} data-feed-key={key} data-phase-count={entry.shown.length} data-row-time={timestamp(entry.latest.created_at)} className="relative min-w-0 shrink-0">
        {dividerBefore === key && <WorkSinceAway />}
        <details className="rounded-lg border border-border/50 bg-transparent text-xs text-muted-foreground transition-colors hover:bg-accent/45">
          <summary className="min-h-8 pointer-coarse:min-h-11 cursor-pointer px-3 py-1.5 [overflow-wrap:anywhere] focus-visible:ring-2 focus-visible:ring-ring">
            {entry.latest.summary || "活动事件"} · {formatWhen(entry.latest.created_at)} · 共 {entry.shown.length} 条
          </summary>
          <ul className="space-y-2 border-t border-border py-2">
            {entry.shown.map(event => <li key={event.seq}>{activityBody(event, true)}</li>)}
          </ul>
        </details>
      </div>;
    }
    const row = entry.row;
    if (row.source === "tool") {
      const badge = toolSemanticBadge(row.name, row.args, row.result);
      return <Fragment key={row.key}>
      {dividerBefore === row.key && <WorkSinceAway />}
      <details data-feed-key={row.key} data-row-time={Number.isFinite(row.time) ? row.time : undefined}
        className={cn("shrink-0 rounded-lg border text-xs transition-colors",
          row.isError ? "border-destructive/40 bg-destructive/5" : "border-border/50 bg-transparent hover:bg-accent/45")}>
      <summary className={cn("flex min-h-8 pointer-coarse:min-h-11 cursor-pointer flex-wrap items-center gap-2 break-words px-3 py-1.5 focus-visible:ring-2 focus-visible:ring-ring",
        row.isError && "font-medium text-destructive")}>
        <span>工具 · {row.name} · {row.isError ? "失败" : row.result === undefined ? "进行中" : "完成"}</span>
        {badge.tag && (
          <code className="max-w-[26rem] truncate rounded bg-muted/70 px-1.5 py-0.5 font-mono text-[11px] text-foreground/85">
            {badge.tag}
          </code>
        )}
        {badge.stats && (
          <span className="shrink-0 font-mono text-[11px] text-muted-foreground">{badge.stats}</span>
        )}
      </summary>
      {badge.preview && (
        <pre className="mx-3 mb-2 max-h-20 overflow-hidden whitespace-pre-wrap rounded bg-muted/40 px-2 py-1 font-mono text-[11px] text-muted-foreground">
          {badge.preview}
        </pre>
      )}
      <div className="space-y-2 border-t border-border p-3">
        {row.args !== undefined && <pre className="whitespace-pre-wrap [overflow-wrap:anywhere]">{text(row.args)}</pre>}
        {row.result !== undefined && <pre className="whitespace-pre-wrap [overflow-wrap:anywhere]">{text(row.result)}</pre>}
      </div>
    </details></Fragment>;
    }
    const criticalTaskEvent = row.source === "task-event" && isCriticalTaskEvent(row.kind);
    const destructiveTaskEvent = row.source === "task-event" && DESTRUCTIVE_TASK_EVENT_KINDS.has(row.kind);
    return <div key={row.key} data-feed-key={row.key} data-row-time={Number.isFinite(row.time) ? row.time : undefined} data-activity-seq={row.source === "activity" ? row.id : undefined} className="relative min-w-0 shrink-0">
      {dividerBefore === row.key && <WorkSinceAway />}
      {row.source === "message" ? (
        <WorkMessageRow
          message={row.message}
          onOpenArtifact={onOpenArtifact}
          messageArtifacts={artifactsByMessage?.get(row.message.id)}
          inlineVisualsEnabled={inlineVisualsEnabled}
        />
      ) : row.source === "task-event" ? criticalTaskEvent ? (
          <div
            role={destructiveTaskEvent ? "alert" : "status"}
            data-critical-event={row.kind}
            className={cn(
              "rounded border px-3 py-2 text-xs",
              destructiveTaskEvent
                ? "border-destructive/50 bg-destructive/5 text-foreground"
                : "border-warning/50 bg-warning/5 text-foreground",
            )}
          >
            <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{row.kind} · {row.text}</p>
            {row.code?.map((command) => (
              <code key={command} className="mt-2 block whitespace-pre-wrap rounded bg-muted px-2 py-1 font-mono [overflow-wrap:anywhere]">{command}</code>
            ))}
          </div>
        ) : <details className="rounded-lg border border-border/60 bg-card/40 text-xs text-muted-foreground transition-colors hover:bg-accent/50">
            <summary className="min-h-11 cursor-pointer px-3 py-2 focus-visible:ring-2 focus-visible:ring-ring">任务事件</summary>
            <p className="px-3 pb-2 whitespace-pre-wrap [overflow-wrap:anywhere]">{row.kind} · {row.text}</p>
            {row.code?.map((command) => (
              <code key={command} className="mx-3 mb-2 block whitespace-pre-wrap rounded bg-muted px-2 py-1 font-mono [overflow-wrap:anywhere]">{command}</code>
            ))}
          </details>
          : row.source === "activity" ? <details open={row.activity.kind === "error" || undefined}
              className={cn("rounded-lg border text-xs transition-colors",
                row.activity.kind === "error"
                  ? "border-destructive/40 bg-destructive/5 text-destructive"
                  : "border-border/60 bg-card/40 text-muted-foreground hover:bg-accent/50")}>
              <summary className="min-h-11 cursor-pointer px-3 py-2 [overflow-wrap:anywhere] focus-visible:ring-2 focus-visible:ring-ring">
                {row.activity.summary || "活动事件"} · {formatWhen(row.activity.created_at)}
              </summary>
              {activityBody(row.activity, row.activity.kind === "phase")}
            </details>
            : null}
    </div>;
  };

  return (
    <>
      {shared && <PlaceNow><WorkNow task={shared} messages={messages} onGateChanged={onGateChanged} liveWorkers={liveWorkers} /></PlaceNow>}
      {taskId && <div className="border-b border-border">
        <Button type="button" variant="outline" className="my-2" aria-pressed={showAll} onClick={() => setShowAll(value => !value)}>显示全部活动</Button>
      </div>}
      {taskId && view.loading && <p role="status" data-work-rows-loading className="text-xs text-muted-foreground">正在加载活动…</p>}
      {taskId && !view.loading && !view.error && !view.events.length && <p role="status" className="text-xs text-muted-foreground">暂无活动</p>}
      {view.error && <p role="alert" className="flex flex-wrap items-center gap-2 text-sm text-destructive">
        活动读取失败<Button variant="outline" onClick={() => view.error === "earlier" ? earlierRequest.current?.() : setRetry(n => n + 1)}>重试</Button>
      </p>}
      {view.hasMore && <Button variant="outline" disabled={view.loading || view.earlier} onClick={() => earlierRequest.current?.()}>
        {view.earlier ? "正在加载活动…" : "加载更早活动"}
      </Button>}
      <VirtualizedFeedList
        items={shown}
        getKey={getEntryKey}
        scrollElement={scrollElement}
        threadKey={cacheKey}
        renderItem={renderEntry}
      />
    </>
  );
}
