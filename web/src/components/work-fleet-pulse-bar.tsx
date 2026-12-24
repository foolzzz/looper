import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertCircle, ChevronRight, Loader2, Zap } from "lucide-react";
import {
  fetchFleetPulse,
  type FleetPulseResponse,
  type FleetPulseWorker,
  type LiveWorkerActivityKind,
} from "@/lib/api-live-workers";
import { useWorkLocale } from "@/lib/i18n";
import {
  realtimeHub,
  type LiveWorkerDeltaEvent,
  type LiveWorkerStateEvent,
} from "@/lib/realtime-hub";
import { cn } from "@/lib/utils";
import { formatElapsedCompact } from "@/lib/workspace-tabs-store";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const MAX_CAPSULES = 6;
const RESYNC_DEBOUNCE_MS = 600;

function condenseMicroText(text: string | null | undefined, max = 42): string {
  const cleaned = String(text ?? "").replace(/\s+/g, " ").trim();
  if (!cleaned) return "";
  return cleaned.length <= max ? cleaned : `${cleaned.slice(0, max - 1).trimEnd()}…`;
}

function deltaKindToActivityKind(kind: string): LiveWorkerActivityKind {
  if (kind === "tool_start" || kind === "tool_end" || kind === "tool") return "tool";
  if (kind === "thinking") return "thinking";
  if (kind === "assistant") return "assistant";
  if (kind === "room") return "room";
  if (kind === "done" || kind === "error") return "idle";
  return null;
}

export function WorkFleetPulseBar({
  onSelectWorker,
  onOpenGates,
  onFleetSnapshot,
  hideVisual = false,
}: {
  onSelectWorker: (worker: FleetPulseWorker, options: { openInSidePane: boolean }) => void;
  onOpenGates?: () => void;
  onFleetSnapshot?: (snapshot: FleetPulseResponse) => void;
  /** Keep background fleet state sync active while deferring visual chrome to the native Desktop top bar. */
  hideVisual?: boolean;
}) {
  const { tx } = useWorkLocale();
  const [pulse, setPulse] = useState<FleetPulseResponse | null>(null);
  const [supported, setSupported] = useState<boolean | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const resyncTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const onSnapshotRef = useRef(onFleetSnapshot);
  onSnapshotRef.current = onFleetSnapshot;

  const loadPulse = useCallback(async (signal?: AbortSignal) => {
    const data = await fetchFleetPulse({ limit: 30 }, signal);
    if (signal?.aborted) return;
    if (!data) {
      setSupported((prev) => (prev === null ? false : prev));
      return;
    }
    setSupported(true);
    setPulse(data);
    onSnapshotRef.current?.(data);
  }, []);

  useEffect(() => {
    const ctrl = new AbortController();
    void loadPulse(ctrl.signal);
    return () => {
      ctrl.abort();
      if (resyncTimerRef.current) {
        clearTimeout(resyncTimerRef.current);
        resyncTimerRef.current = null;
      }
    };
  }, [loadPulse]);

  const scheduleResync = useCallback(() => {
    if (supported === false) return;
    if (resyncTimerRef.current) clearTimeout(resyncTimerRef.current);
    resyncTimerRef.current = setTimeout(() => {
      resyncTimerRef.current = null;
      void loadPulse();
    }, RESYNC_DEBOUNCE_MS);
  }, [supported, loadPulse]);

  useEffect(() => {
    return realtimeHub.subscribe(
      ["live_worker.state", "live_worker.delta", "task.changed", "gate.changed"],
      (topic, data) => {
        if (topic === "task.changed" || topic === "gate.changed") {
          scheduleResync();
          return;
        }
        if (topic === "live_worker.state") {
          const ev = data as unknown as LiveWorkerStateEvent;
          const worker = ev.worker;
          const dispatchId = ev.dispatch_id || worker?.dispatch_id;
          if (!dispatchId) return;
          setSupported(true);
          setPulse((prev) => {
            const base: FleetPulseResponse = prev ?? {
              server_time: new Date().toISOString(),
              summary: {
                working_sessions: 0,
                active_workers: 0,
                needs_you_sessions: 0,
                waiting_gates: 0,
              },
              active_sessions: [],
              active_workers: [],
            };
            const nextState = worker?.state ?? (ev.state as FleetPulseWorker["state"]);
            const isTerminal = nextState === "released" || nextState === "failed";
            const existing = base.active_workers.find((w) => w.dispatch_id === dispatchId);
            let nextWorkers: FleetPulseWorker[];
            if (isTerminal) {
              nextWorkers = base.active_workers.filter((w) => w.dispatch_id !== dispatchId);
            } else if (existing) {
              nextWorkers = base.active_workers.map((w) =>
                w.dispatch_id === dispatchId
                  ? {
                      ...w,
                      state: nextState || w.state,
                      current_activity:
                        worker?.current_activity !== undefined
                          ? worker.current_activity
                          : nextState === "idle"
                            ? null
                            : w.current_activity,
                      current_activity_kind:
                        worker?.current_activity_kind !== undefined
                          ? worker.current_activity_kind
                          : nextState === "idle"
                            ? "idle"
                            : w.current_activity_kind,
                      current_activity_started_at:
                        worker?.current_activity_started_at !== undefined
                          ? worker.current_activity_started_at
                          : nextState === "idle"
                            ? null
                            : w.current_activity_started_at,
                      updated_at: ev.ts ?? w.updated_at,
                    }
                  : w,
              );
            } else if (worker) {
              nextWorkers = [
                {
                  dispatch_id: worker.dispatch_id,
                  task_id: worker.task_id ?? null,
                  manager_id: worker.manager_id,
                  bot_name: worker.manager_id === "manager" ? tx("秘书", "Secretary") : worker.manager_id,
                  coordinator_session_key: null,
                  chat_session_id: worker.chat_session_id ?? null,
                  seat_key: worker.seat_key,
                  role_kind: worker.role_kind,
                  role_key: worker.role_key,
                  title: worker.title,
                  state: worker.state,
                  work_dir: worker.work_dir,
                  worktree_mode: worker.worktree_mode,
                  project_id: worker.project_id ?? null,
                  parent_dispatch_id: worker.parent_dispatch_id ?? null,
                  tree_depth: worker.tree_depth ?? 1,
                  current_activity: worker.current_activity ?? null,
                  current_activity_kind: worker.current_activity_kind ?? null,
                  current_activity_started_at: worker.current_activity_started_at ?? null,
                  updated_at: worker.updated_at ?? ev.ts ?? null,
                },
                ...base.active_workers,
              ];
            } else {
              nextWorkers = base.active_workers;
            }
            return {
              ...base,
              summary: {
                ...base.summary,
                active_workers: nextWorkers.length,
              },
              active_workers: nextWorkers,
            };
          });
          return;
        }
        if (topic === "live_worker.delta") {
          const ev = data as unknown as LiveWorkerDeltaEvent;
          if (!ev.dispatch_id) return;
          const actKind = deltaKindToActivityKind(ev.kind);
          if (!actKind) return;
          const labelFromMeta =
            ev.meta && typeof ev.meta.label === "string"
              ? ev.meta.label
              : ev.meta && typeof ev.meta.name === "string"
                ? ev.meta.name
                : "";
          const summary =
            actKind === "idle"
              ? null
              : condenseMicroText(labelFromMeta || ev.text, 80) || (actKind === "thinking" ? tx("思考中…", "Thinking…") : null);
          const ts = ev.ts || new Date().toISOString();
          setPulse((prev) => {
            if (!prev) return prev;
            let matched = false;
            const nextWorkers = prev.active_workers.map((w) => {
              if (w.dispatch_id !== ev.dispatch_id) return w;
              matched = true;
              if (actKind === "idle") {
                return {
                  ...w,
                  current_activity: null,
                  current_activity_kind: "idle" as const,
                  current_activity_started_at: null,
                };
              }
              const keepStart =
                w.current_activity_kind === actKind
                && (actKind !== "tool" || w.current_activity === summary)
                && Boolean(w.current_activity_started_at);
              return {
                ...w,
                state: w.state === "idle" ? ("working" as const) : w.state,
                current_activity: summary ?? w.current_activity,
                current_activity_kind: actKind,
                current_activity_started_at: keepStart ? w.current_activity_started_at : ts,
              };
            });
            return matched ? { ...prev, active_workers: nextWorkers } : prev;
          });
        }
      },
    );
  }, [scheduleResync, tx]);

  const liveWorkers = useMemo(() => {
    const all = pulse?.active_workers ?? [];
    return [...all].sort((a, b) => {
      const rank = (s: string) => (s === "working" ? 0 : s === "starting" ? 1 : s === "stopping" ? 2 : 3);
      return rank(a.state) - rank(b.state);
    });
  }, [pulse]);

  const hasTimedActivity = useMemo(
    () => liveWorkers.some((w) => w.state === "working" && Boolean(w.current_activity_started_at)),
    [liveWorkers],
  );

  useEffect(() => {
    if (!hasTimedActivity) return;
    setNowMs(Date.now());
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [hasTimedActivity]);

  const waitingGates = pulse?.summary.waiting_gates ?? 0;
  const workingCount = liveWorkers.filter((w) => w.state === "working" || w.state === "starting").length;

  if (hideVisual || !pulse || (liveWorkers.length === 0 && waitingGates === 0)) {
    return null;
  }

  const visibleWorkers = liveWorkers.slice(0, MAX_CAPSULES);
  const overflowCount = Math.max(0, liveWorkers.length - visibleWorkers.length);

  return (
    <div
      data-work-fleet-pulse=""
      role="region"
      aria-label={tx("多 Agent 实时脉搏", "Live Multi-Agent Fleet Pulse")}
      className="flex shrink-0 items-center gap-1.5 overflow-x-auto border-b border-border/60 bg-background/80 px-2.5 py-1 text-[11px] [scrollbar-width:none]"
    >
      {liveWorkers.length > 0 && (
        <span className="inline-flex shrink-0 items-center gap-1 font-medium text-muted-foreground">
          <Zap
            className={cn(
              "h-3 w-3 shrink-0",
              workingCount > 0 ? "text-success motion-safe:animate-pulse" : "text-muted-foreground",
            )}
            aria-hidden="true"
          />
          <span className="hidden sm:inline">
            {tx(`实时 (${workingCount}/${liveWorkers.length})`, `Live (${workingCount}/${liveWorkers.length})`)}
          </span>
        </span>
      )}

      <div className="flex min-w-0 flex-1 items-center gap-1.5">
        {visibleWorkers.map((worker) => {
          const isRunning = worker.state === "working" || worker.state === "starting";
          const activityText =
            condenseMicroText(worker.current_activity, 34)
            || (isRunning ? tx("执行中", "working") : tx("待命", "idle"));
          const elapsed = isRunning ? formatElapsedCompact(worker.current_activity_started_at, nowMs) : "";
          const botLabel = worker.bot_name || worker.manager_id;
          return (
            <button
              key={worker.dispatch_id}
              type="button"
              data-fleet-worker-capsule={worker.dispatch_id}
              data-fleet-worker-seat={worker.seat_key}
              title={tx(
                `${botLabel} › ${worker.seat_key}: ${activityText}（点击聚焦 · Shift+点击右侧分屏）`,
                `${botLabel} › ${worker.seat_key}: ${activityText} (Click to focus · Shift+Click to open in split pane)`,
              )}
              onClick={(e) => onSelectWorker(worker, { openInSidePane: e.shiftKey })}
              className={cn(
                "inline-flex max-w-[20rem] shrink-0 items-center gap-1 rounded-full border px-2 py-0.5 transition-colors pointer-coarse:min-h-11",
                FOCUS,
                isRunning
                  ? "border-primary/35 bg-primary/10 text-foreground hover:bg-primary/15"
                  : "border-border/70 bg-muted/50 text-muted-foreground hover:bg-accent hover:text-foreground",
              )}
            >
              {isRunning ? (
                <Loader2
                  aria-hidden="true"
                  data-fleet-working-spinner=""
                  className="h-3 w-3 shrink-0 motion-safe:animate-spin text-primary"
                />
              ) : (
                <span
                  aria-hidden="true"
                  className="h-1.5 w-1.5 shrink-0 rounded-full bg-muted-foreground/50"
                />
              )}
              <span className="shrink-0 font-medium text-foreground/90">{botLabel}</span>
              <ChevronRight className="h-2.5 w-2.5 shrink-0 opacity-50" aria-hidden="true" />
              <span className="shrink-0 font-mono text-[10.5px]">{worker.seat_key}</span>
              <span aria-hidden="true" className="opacity-45">:</span>
              <span className="min-w-0 truncate text-muted-foreground">{activityText}</span>
              {elapsed && (
                <span className="shrink-0 font-mono text-[10px] tabular-nums text-muted-foreground/85">
                  · {elapsed}
                </span>
              )}
            </button>
          );
        })}

        {overflowCount > 0 && (
          <span className="shrink-0 rounded-full bg-muted/70 px-1.5 py-0.5 text-[10px] font-medium tabular-nums text-muted-foreground">
            +{overflowCount}
          </span>
        )}
      </div>

      {waitingGates > 0 && (
        <button
          type="button"
          data-fleet-gates-badge=""
          onClick={onOpenGates}
          className={cn(
            "inline-flex shrink-0 items-center gap-1 rounded-full border border-warning/35 bg-warning/10 px-2 py-0.5 text-[11px] font-medium text-warning transition-colors hover:bg-warning/15 pointer-coarse:min-h-11",
            FOCUS,
          )}
        >
          <AlertCircle className="h-3 w-3 shrink-0" aria-hidden="true" />
          <span>
            {tx(`${waitingGates} 门禁待确认`, `${waitingGates} gate${waitingGates === 1 ? "" : "s"}`)}
          </span>
        </button>
      )}
    </div>
  );
}
