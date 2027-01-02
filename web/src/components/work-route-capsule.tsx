import { useEffect, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  ChevronDown,
  ExternalLink,
  GitBranch,
  Loader2,
  MessageSquareMore,
  RotateCcw,
  Undo2,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { fetchManagerRoster, type ManagerRosterItem } from "@/components/work-agent-sessions";
import { listBotSessions, type BotSessionItem } from "@/lib/api-sessions";
import {
  confirmRouteProposal,
  findSessionRouteEventById,
  recallSessionEvent,
  rerouteSessionEvent,
  routeTargetHref,
  type ParsedRouteBlock,
  type ParsedRouteCapsuleBlock,
  type ParsedRouteProposalBlock,
  type RouteCandidate,
  type SessionRouteState,
} from "@/lib/api-session-routing";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const ACTION_BTN = cn(
  "inline-flex items-center gap-1 rounded border border-border/75 bg-background px-2 py-0.5 text-[11px] font-medium text-foreground transition-colors hover:bg-accent disabled:opacity-50 pointer-coarse:min-h-11 pointer-coarse:px-3",
  FOCUS,
);

function stateDotClass(state: SessionRouteState): string {
  if (state === "routed") return "bg-success";
  if (state === "rerouted" || state === "needs_you" || state === "proposed") return "bg-warning";
  return "bg-muted-foreground";
}

function ReroutePopover({
  popoverId,
  eventId,
  initialBotId,
  mode,
  externalSubmitting = false,
  onSubmittingChange,
  sourceBotId,
  onCompleted,
  onClose,
}: {
  popoverId: string;
  eventId: string;
  initialBotId?: string;
  mode: "reroute" | "confirm";
  externalSubmitting?: boolean;
  onSubmittingChange?: (busy: boolean) => void;
  sourceBotId?: string;
  onCompleted: (next: {
    eventId: string;
    toBotId: string;
    toBotName: string;
    targetSessionKey: string;
    chatSessionId: string | null;
    legacyTaskId: string | null;
    state: SessionRouteState;
  }) => void;
  onClose: () => void;
}) {
  const { tx } = useWorkLocale();
  const [roster, setRoster] = useState<ManagerRosterItem[]>([]);
  const [rosterLoading, setRosterLoading] = useState(true);
  const [selectedBot, setSelectedBot] = useState<string>(mode === "confirm" ? (initialBotId || "") : "");
  const [sessions, setSessions] = useState<BotSessionItem[]>([]);
  const [sessionsLoading, setSessionsLoading] = useState(false);
  const [selectedSessionKey, setSelectedSessionKey] = useState<string>("new");
  const [handoffSummary, setHandoffSummary] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [rosterTick, setRosterTick] = useState(0);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    setRosterLoading(true);
    setError(null);
    fetchManagerRoster(ctrl.signal)
      .then((items) => {
        if (!live || ctrl.signal.aborted) return;
        const enabled = items.filter((item) => item.enabled !== false);
        setRoster(enabled);
        setSelectedBot((prev) => {
          if (prev && enabled.some((b) => b.id === prev)) return prev;
          if (mode === "reroute") {
            const alternate = enabled.find((b) => b.id !== initialBotId);
            if (alternate) return alternate.id;
          }
          if (initialBotId && enabled.some((b) => b.id === initialBotId)) return initialBotId;
          return enabled[0]?.id ?? "";
        });
        setRosterLoading(false);
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        setError(errorText(err));
        setRosterLoading(false);
      });
    return () => {
      live = false;
      ctrl.abort();
    };
  }, [initialBotId, mode, rosterTick]);

  useEffect(() => {
    if (!selectedBot) {
      setSessions([]);
      return;
    }
    const ctrl = new AbortController();
    let live = true;
    setSessionsLoading(true);
    setSelectedSessionKey("new");
    listBotSessions({ bot_id: selectedBot, lifecycle_state: "active", limit: 20 }, ctrl.signal)
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        setSessions(res.items);
        setSessionsLoading(false);
      })
      .catch(() => {
        if (!live || ctrl.signal.aborted) return;
        setSessions([]);
        setSessionsLoading(false);
      });
    return () => {
      live = false;
      ctrl.abort();
    };
  }, [selectedBot]);

  const effectiveSubmitting = submitting || externalSubmitting;

  const handleSubmit = async () => {
    if (!selectedBot || effectiveSubmitting) return;
    setSubmitting(true);
    onSubmittingChange?.(true);
    setError(null);
    try {
      const botName = roster.find((b) => b.id === selectedBot)?.name || selectedBot;
      if (mode === "confirm") {
        const targetKey = selectedSessionKey || "new";
        const res = await confirmRouteProposal({
          event_id: eventId,
          to_bot_id: selectedBot,
          target_session_key: targetKey,
          idempotency_key: `confirm:${eventId}:${selectedBot}:${targetKey}`,
        });
        onCompleted({
          eventId: res.event.id,
          toBotId: res.event.to_bot_id,
          toBotName: res.target_session.bot_name || botName,
          targetSessionKey: res.target_session.session_key,
          chatSessionId: res.target_session.chat_session_id,
          legacyTaskId: res.target_session.legacy_task_id,
          state: "routed",
        });
      } else {
        const res = await rerouteSessionEvent({
          event_id: eventId,
          to_bot_id: selectedBot,
          target_session_key: selectedSessionKey || "new",
          ...(handoffSummary.trim() ? { handoff_summary: handoffSummary.trim() } : {}),
        });
        onCompleted({
          eventId: res.new_event.id,
          toBotId: res.new_event.to_bot_id,
          toBotName: res.target_session.bot_name || botName,
          targetSessionKey: res.target_session.session_key,
          chatSessionId: res.target_session.chat_session_id,
          legacyTaskId: res.target_session.legacy_task_id,
          state: "rerouted",
        });
      }
      onClose();
    } catch (err) {
      if (mode === "confirm") {
        try {
          const settled = await findSessionRouteEventById(eventId, { bot_id: sourceBotId });
          if (settled && (settled.state === "routed" || settled.state === "rerouted")) {
            const settledBotName =
              roster.find((b) => b.id === settled.to_bot_id)?.name || settled.to_bot_id;
            onCompleted({
              eventId: settled.id,
              toBotId: settled.to_bot_id,
              toBotName: settledBotName,
              targetSessionKey: settled.target_session_key,
              chatSessionId: null,
              legacyTaskId: null,
              state: settled.state,
            });
            onClose();
            return;
          }
        } catch {
          // Fall through to showing the original error when reconciliation fails.
        }
      }
      setError(errorText(err));
    } finally {
      setSubmitting(false);
      onSubmittingChange?.(false);
    }
  };

  const regionTitle =
    mode === "confirm"
      ? tx("选择目标 Bot 与会话", "Select target Bot & Session")
      : tx("改派到其他 Bot 或会话", "Reroute to another Bot or Session");

  return (
    <div
      id={popoverId}
      role="region"
      aria-label={regionTitle}
      data-route-reroute-popover={eventId}
      onKeyDown={(e) => {
        if (e.key === "Escape" && !e.nativeEvent.isComposing) {
          e.preventDefault();
          e.stopPropagation();
          onClose();
        }
      }}
      className="space-y-2 border-t border-border/60 bg-background/80 px-3 py-2.5 text-[11px]"
    >
      <div className="flex items-center justify-between gap-2">
        <span className="font-medium text-foreground">{regionTitle}</span>
        <button
          type="button"
          aria-label={tx("关闭改派面板", "Close reroute panel")}
          onClick={onClose}
          className={cn("inline-flex items-center justify-center rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground pointer-coarse:min-h-11 pointer-coarse:min-w-11", FOCUS)}
        >
          <X className="h-3 w-3" aria-hidden="true" />
        </button>
      </div>

      {rosterLoading ? (
        <div className="flex items-center gap-1.5 text-muted-foreground">
          <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
          <span>{tx("加载可用 Bot…", "Loading available Bots…")}</span>
        </div>
      ) : roster.length === 0 ? (
        <p className="text-muted-foreground">{tx("暂无可用 Bot", "No available Bots")}</p>
      ) : (
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          <label className="flex flex-col gap-1">
            <span className="text-[10px] font-medium text-muted-foreground">{tx("目标 Bot", "Target Bot")}</span>
            <select
              data-route-reroute-bot=""
              aria-label={tx("目标 Bot", "Target Bot")}
              disabled={submitting}
              value={selectedBot}
              onChange={(e) => setSelectedBot(e.target.value)}
              className={cn("h-7 rounded border border-border bg-background px-2 text-xs text-foreground pointer-coarse:min-h-11", FOCUS)}
            >
              {roster.map((bot) => (
                <option key={bot.id} value={bot.id} className="bg-popover text-popover-foreground">
                  {bot.name && bot.name !== bot.id ? `${bot.name} (${bot.id})` : bot.id}
                </option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-[10px] font-medium text-muted-foreground">
              {tx("目标会话", "Target Session")}
              {sessionsLoading ? ` · ${tx("加载中…", "Loading…")}` : ""}
            </span>
            <select
              data-route-reroute-session=""
              aria-label={tx("目标会话", "Target Session")}
              disabled={submitting || sessionsLoading}
              value={selectedSessionKey}
              onChange={(e) => setSelectedSessionKey(e.target.value)}
              className={cn("h-7 rounded border border-border bg-background px-2 text-xs text-foreground pointer-coarse:min-h-11", FOCUS)}
            >
              <option value="new" className="bg-popover text-popover-foreground">
                {tx("+ 新建会话", "+ New session")}
              </option>
              {sessions.map((s) => (
                <option key={s.session_key} value={s.session_key} className="bg-popover text-popover-foreground">
                  {s.title || s.session_key}
                </option>
              ))}
            </select>
          </label>
        </div>
      )}

      {mode === "reroute" && (
        <input
          type="text"
          data-route-reroute-note=""
          aria-label={tx("交接说明（可选）", "Handoff note (optional)")}
          value={handoffSummary}
          onChange={(e) => setHandoffSummary(e.target.value)}
          placeholder={tx("可选：补充交接说明（例如：该问题属于前端范畴）", "Optional handoff note (e.g., belongs to frontend domain)")}
          className={cn("h-7 w-full rounded border border-border bg-background px-2 text-xs text-foreground placeholder:text-muted-foreground pointer-coarse:min-h-11", FOCUS)}
        />
      )}

      {error && (
        <div role="alert" data-route-popover-error="" className="flex flex-wrap items-center justify-between gap-2 rounded bg-destructive/10 px-2 py-1 text-destructive">
          <span>{error}</span>
          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={() => (roster.length === 0 ? setRosterTick((n) => n + 1) : void handleSubmit())}
              className={cn("rounded px-1.5 py-0.5 font-medium underline-offset-2 hover:underline pointer-coarse:min-h-11", FOCUS)}
            >
              {tx("重试", "Retry")}
            </button>
            <button
              type="button"
              aria-label={tx("关闭错误", "Dismiss error")}
              onClick={() => setError(null)}
              className={cn("rounded p-0.5 hover:bg-destructive/15 pointer-coarse:min-h-11 pointer-coarse:min-w-11", FOCUS)}
            >
              <X className="h-3 w-3" aria-hidden="true" />
            </button>
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center justify-end gap-1.5">
        <button type="button" onClick={onClose} disabled={effectiveSubmitting} className={ACTION_BTN}>
          {tx("取消", "Cancel")}
        </button>
        <button
          type="button"
          data-route-reroute-confirm=""
          disabled={effectiveSubmitting || !selectedBot}
          onClick={() => void handleSubmit()}
          className={cn(
            "inline-flex items-center gap-1 rounded bg-primary px-2.5 py-1 text-[11px] font-medium text-primary-foreground transition-opacity hover:opacity-90 disabled:opacity-50 pointer-coarse:min-h-11 pointer-coarse:px-3",
            FOCUS,
          )}
        >
          {effectiveSubmitting && <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />}
          <span>{mode === "confirm" ? tx("确认派发", "Confirm Dispatch") : tx("确认改派", "Confirm Reroute")}</span>
        </button>
      </div>
    </div>
  );
}

function RouteCapsuleCard({ block }: { block: ParsedRouteCapsuleBlock }) {
  const { tx } = useWorkLocale();
  const [state, setState] = useState<SessionRouteState>(block.state);
  const [activeEventId, setActiveEventId] = useState(block.event_id);
  const [toBotId, setToBotId] = useState(block.to_bot_id);
  const [toBotName, setToBotName] = useState(block.to_bot_name || block.to_bot_id);
  const [targetSessionKey, setTargetSessionKey] = useState(block.target_session_key);
  const [chatSessionId, setChatSessionId] = useState<string | null>(block.chat_session_id);
  const [legacyTaskId, setLegacyTaskId] = useState<string | null>(block.legacy_task_id);
  const [rerouteOpen, setRerouteOpen] = useState(false);
  const [recalling, setRecalling] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setState(block.state);
    setActiveEventId(block.event_id);
    setToBotId(block.to_bot_id);
    setToBotName(block.to_bot_name || block.to_bot_id);
    setTargetSessionKey(block.target_session_key);
    setChatSessionId(block.chat_session_id);
    setLegacyTaskId(block.legacy_task_id);
    setRerouteOpen(false);
    setError(null);
  }, [block.raw]);

  const isConsult = block.route_kind === "consult";
  const isRecalled = state === "recalled";
  const targetHref = routeTargetHref(toBotId, targetSessionKey, chatSessionId, legacyTaskId);
  const fromBotLabel = block.from_bot_name || tx("秘书", "Secretary");
  const popoverId = `route-reroute-${activeEventId}`;

  const stateLabel = isRecalled
    ? tx("已撤回", "Recalled")
    : state === "rerouted"
      ? tx("已改派", "Rerouted")
      : isConsult
        ? tx("协办咨询", "Consult")
        : tx("已派发", "Routed");

  const handleRecall = async () => {
    if (recalling || isRecalled) return;
    setRecalling(true);
    setError(null);
    try {
      await recallSessionEvent({ event_id: activeEventId });
      setState("recalled");
      setRerouteOpen(false);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setRecalling(false);
    }
  };

  return (
    <div
      data-work-route-capsule="capsule"
      data-route-event-id={activeEventId}
      data-route-state={state}
      className={cn(
        "rounded-lg border text-xs text-foreground transition-colors",
        isRecalled
          ? "border-border/50 bg-muted/20 text-muted-foreground"
          : state === "rerouted"
            ? "border-warning/45 bg-warning/5"
            : "border-border/75 bg-muted/35",
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <span aria-hidden="true" className={cn("h-2 w-2 shrink-0 rounded-full", stateDotClass(state))} />
          {isConsult ? (
            <MessageSquareMore className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
          ) : (
            <GitBranch className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
          )}
          <span className="shrink-0 font-medium text-muted-foreground">{stateLabel}</span>
          <span className="inline-flex min-w-0 items-center gap-1 font-medium text-foreground">
            <span className="truncate">{fromBotLabel}</span>
            <ArrowRight className="h-3 w-3 shrink-0 text-muted-foreground" aria-hidden="true" />
            <span className="truncate text-primary">{toBotName}</span>
          </span>
          {block.subject && (
            <>
              <span aria-hidden="true" className="text-muted-foreground">·</span>
              <span className={cn("truncate", isRecalled && "line-through")}>{block.subject}</span>
            </>
          )}
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          {!isRecalled && (
            <a
              href={targetHref}
              data-route-capsule-open={activeEventId}
              className={cn(
                "inline-flex items-center gap-1 rounded border border-border bg-background px-2 py-0.5 text-[11px] font-medium text-primary transition-colors hover:bg-accent pointer-coarse:min-h-11 pointer-coarse:px-3",
                FOCUS,
              )}
            >
              <span>{tx("打开会话", "Open Session")}</span>
              <ExternalLink className="h-2.5 w-2.5" aria-hidden="true" />
            </a>
          )}
          {!isRecalled && !isConsult && (
            <button
              type="button"
              data-route-capsule-reroute-toggle={activeEventId}
              aria-expanded={rerouteOpen}
              aria-controls={popoverId}
              onClick={() => setRerouteOpen((v) => !v)}
              className={ACTION_BTN}
            >
              <RotateCcw className="h-3 w-3" aria-hidden="true" />
              <span>{tx("改派", "Reroute")}</span>
              <ChevronDown
                className={cn("h-3 w-3 opacity-70 transition-transform", rerouteOpen && "rotate-180")}
                aria-hidden="true"
              />
            </button>
          )}
          {!isRecalled && (
            <button
              type="button"
              data-route-capsule-recall={activeEventId}
              disabled={recalling}
              onClick={() => void handleRecall()}
              className={cn(
                "inline-flex items-center gap-1 rounded border border-border/75 bg-background px-2 py-0.5 text-[11px] text-muted-foreground transition-colors hover:border-destructive/40 hover:bg-destructive/10 hover:text-destructive disabled:opacity-50 pointer-coarse:min-h-11 pointer-coarse:px-3",
                FOCUS,
              )}
            >
              {recalling ? (
                <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
              ) : (
                <Undo2 className="h-3 w-3" aria-hidden="true" />
              )}
              <span>{tx("撤回", "Recall")}</span>
            </button>
          )}
        </div>
      </div>

      {error && (
        <div
          role="alert"
          data-route-capsule-error={activeEventId}
          className="flex flex-wrap items-center justify-between gap-2 border-t border-destructive/30 bg-destructive/10 px-3 py-1.5 text-[11px] text-destructive"
        >
          <span>{error}</span>
          <div className="flex items-center gap-1">
            <button
              type="button"
              data-route-capsule-retry={activeEventId}
              onClick={() => void handleRecall()}
              className={cn("rounded px-1.5 py-0.5 font-medium underline-offset-2 hover:underline pointer-coarse:min-h-11", FOCUS)}
            >
              {tx("重试", "Retry")}
            </button>
            <button
              type="button"
              aria-label={tx("关闭错误", "Dismiss error")}
              onClick={() => setError(null)}
              className={cn("rounded p-0.5 hover:bg-destructive/15 pointer-coarse:min-h-11 pointer-coarse:min-w-11", FOCUS)}
            >
              <X className="h-3 w-3" aria-hidden="true" />
            </button>
          </div>
        </div>
      )}

      {rerouteOpen && (
        <ReroutePopover
          popoverId={popoverId}
          eventId={activeEventId}
          initialBotId={toBotId}
          mode="reroute"
          onClose={() => setRerouteOpen(false)}
          onCompleted={(next) => {
            setActiveEventId(next.eventId);
            setToBotId(next.toBotId);
            setToBotName(next.toBotName);
            setTargetSessionKey(next.targetSessionKey);
            setChatSessionId(next.chatSessionId);
            setLegacyTaskId(next.legacyTaskId);
            setState("rerouted");
            setError(null);
          }}
        />
      )}
    </div>
  );
}

function RouteProposalCard({ block }: { block: ParsedRouteProposalBlock }) {
  const { tx } = useWorkLocale();
  const [confirmed, setConfirmed] = useState<{
    eventId: string;
    toBotId: string;
    toBotName: string;
    targetSessionKey: string;
    chatSessionId: string | null;
    legacyTaskId: string | null;
  } | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [popoverBusy, setPopoverBusy] = useState(false);
  const [lastCandidate, setLastCandidate] = useState<RouteCandidate | null>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const anyBusy = busyKey !== null || popoverBusy;

  useEffect(() => {
    setConfirmed(null);
    setBusyKey(null);
    setPopoverBusy(false);
    setLastCandidate(null);
    setPickerOpen(false);
    setError(null);
  }, [block.raw]);

  if (confirmed) {
    return (
      <RouteCapsuleCard
        block={{
          kind: "capsule",
          event_id: confirmed.eventId,
          state: "routed",
          route_kind: "auto_route",
          from_bot_id: block.from_bot_id,
          from_bot_name: block.from_bot_name,
          to_bot_id: confirmed.toBotId,
          to_bot_name: confirmed.toBotName,
          target_session_key: confirmed.targetSessionKey,
          chat_session_id: confirmed.chatSessionId,
          legacy_task_id: confirmed.legacyTaskId,
          target_mode: "existing_session",
          subject: block.subject,
          project_id: null,
          confidence: 1,
          hop_depth: block.hop_depth,
          raw: `${block.raw}#confirmed:${confirmed.eventId}:${confirmed.toBotId}:${confirmed.targetSessionKey}`,
        }}
      />
    );
  }

  const handleConfirmCandidate = async (cand: RouteCandidate) => {
    const targetKey = cand.target_session_key || "new";
    const key = `${cand.to_bot_id}:${targetKey}`;
    if (anyBusy) return;
    setBusyKey(key);
    setLastCandidate(cand);
    setError(null);
    try {
      const res = await confirmRouteProposal({
        event_id: block.event_id,
        to_bot_id: cand.to_bot_id,
        target_session_key: targetKey,
        idempotency_key: `confirm:${block.event_id}:${cand.to_bot_id}:${targetKey}`,
      });
      setConfirmed({
        eventId: res.event.id,
        toBotId: res.event.to_bot_id,
        toBotName: res.target_session.bot_name || cand.to_bot_name || cand.to_bot_id,
        targetSessionKey: res.target_session.session_key,
        chatSessionId: res.target_session.chat_session_id,
        legacyTaskId: res.target_session.legacy_task_id,
      });
    } catch (err) {
      try {
        const settled = await findSessionRouteEventById(block.event_id, { bot_id: block.from_bot_id });
        if (settled && (settled.state === "routed" || settled.state === "rerouted")) {
          const matchedCand = block.candidates.find((c) => c.to_bot_id === settled.to_bot_id);
          setConfirmed({
            eventId: settled.id,
            toBotId: settled.to_bot_id,
            toBotName: matchedCand?.to_bot_name || settled.to_bot_id,
            targetSessionKey: settled.target_session_key,
            chatSessionId: null,
            legacyTaskId: null,
          });
          setError(null);
          return;
        }
      } catch {
        // Fall through to showing the original error when reconciliation fails.
      }
      setError(errorText(err));
    } finally {
      setBusyKey(null);
    }
  };

  const headline =
    block.reason === "hop_limit_exceeded"
      ? tx(
          `转交已达上限（${block.max_hops ?? 2} 跳），请指定目标会话`,
          `Transfer hop limit reached (${block.max_hops ?? 2} hops) — choose target session`,
        )
      : block.reason === "cycle_detected"
        ? tx("检测到 Bot 间循环转交，请直接确认目标会话", "Routing cycle detected — confirm the target session")
        : block.reason === "disambiguation"
          ? tx("存在多个候选目标，请选择目标 Bot 与会话", "Multiple candidate targets — pick a target Bot & session")
          : tx("路由置信度较低，请选择目标 Bot 与会话", "Low routing confidence — pick a target Bot & session");

  const popoverId = `route-proposal-picker-${block.event_id}`;

  return (
    <div
      data-work-route-capsule="proposal"
      data-route-event-id={block.event_id}
      data-route-needs-you={block.needs_you ? "true" : "false"}
      className={cn(
        "rounded-lg border text-xs text-foreground",
        block.needs_you
          ? "border-warning/55 bg-warning/10"
          : "border-border/75 bg-muted/35",
      )}
    >
      <div className="space-y-2 px-3 py-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-1.5">
            <span aria-hidden="true" className={cn("h-2 w-2 shrink-0 rounded-full", stateDotClass(block.state))} />
            {block.needs_you && <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-warning" aria-hidden="true" />}
            <span className="font-medium text-foreground">{headline}</span>
            {typeof block.confidence === "number" && !block.needs_you && (
              <Badge variant="outline" className="h-4 px-1.5 font-mono text-[10px]">
                {Math.round(block.confidence * 100)}%
              </Badge>
            )}
          </div>
          <button
            type="button"
            data-route-proposal-other={block.event_id}
            aria-expanded={pickerOpen}
            aria-controls={popoverId}
            disabled={anyBusy}
            onClick={() => setPickerOpen((v) => !v)}
            className={ACTION_BTN}
          >
            <span>{tx("其他目标", "Other target")}</span>
            <ChevronDown
              className={cn("h-3 w-3 opacity-70 transition-transform", pickerOpen && "rotate-180")}
              aria-hidden="true"
            />
          </button>
        </div>

        {block.subject && (
          <p className="truncate text-[11px] text-muted-foreground">{block.subject}</p>
        )}

        {block.candidates.length > 0 ? (
          <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label={tx("候选目标会话", "Candidate target sessions")}>
            {block.candidates.map((cand, idx) => {
              const key = `${cand.to_bot_id}:${cand.target_session_key || "new"}`;
              const isBusy = busyKey === key;
              const pillLabel =
                cand.label
                || `${cand.to_bot_name || cand.to_bot_id} · ${
                  !cand.target_session_key || cand.target_session_key === "new"
                    ? tx("新建会话", "New session")
                    : cand.target_session_key
                }`;
              return (
                <button
                  key={`${key}-${idx}`}
                  type="button"
                  data-route-proposal-pill={cand.to_bot_id}
                  disabled={anyBusy}
                  onClick={() => void handleConfirmCandidate(cand)}
                  className={cn(
                    "inline-flex items-center gap-1.5 rounded-full border border-border bg-background px-2.5 py-1 text-[11px] font-medium text-foreground transition-colors hover:border-primary/50 hover:bg-accent disabled:opacity-50 pointer-coarse:min-h-11 pointer-coarse:px-3.5",
                    FOCUS,
                  )}
                >
                  {isBusy && <Loader2 className="h-3 w-3 motion-safe:animate-spin text-primary" aria-hidden="true" />}
                  <span>{pillLabel}</span>
                  {cand.reason && cand.reason !== "hop_limit_exceeded" && cand.reason !== "cycle_detected" && (
                    <span className="text-[10px] font-normal text-muted-foreground">({cand.reason})</span>
                  )}
                </button>
              );
            })}
          </div>
        ) : (
          <p className="text-[11px] text-muted-foreground">
            {tx("暂无推荐候选，请点击「其他目标」手动选择 Bot 与会话。", "No suggested candidates — click “Other target” to pick a Bot & session.")}
          </p>
        )}
      </div>

      {error && (
        <div
          role="alert"
          data-route-proposal-error={block.event_id}
          className="flex flex-wrap items-center justify-between gap-2 border-t border-destructive/30 bg-destructive/10 px-3 py-1.5 text-[11px] text-destructive"
        >
          <span>{error}</span>
          <div className="flex items-center gap-1">
            {lastCandidate && (
              <button
                type="button"
                data-route-proposal-retry={block.event_id}
                onClick={() => void handleConfirmCandidate(lastCandidate)}
                className={cn("rounded px-1.5 py-0.5 font-medium underline-offset-2 hover:underline pointer-coarse:min-h-11", FOCUS)}
              >
                {tx("重试", "Retry")}
              </button>
            )}
            <button
              type="button"
              aria-label={tx("关闭错误", "Dismiss error")}
              onClick={() => setError(null)}
              className={cn("rounded p-0.5 hover:bg-destructive/15 pointer-coarse:min-h-11 pointer-coarse:min-w-11", FOCUS)}
            >
              <X className="h-3 w-3" aria-hidden="true" />
            </button>
          </div>
        </div>
      )}

      {pickerOpen && (
        <ReroutePopover
          popoverId={popoverId}
          eventId={block.event_id}
          initialBotId={block.to_bot_id || block.candidates[0]?.to_bot_id}
          mode="confirm"
          externalSubmitting={busyKey !== null}
          onSubmittingChange={setPopoverBusy}
          sourceBotId={block.from_bot_id}
          onClose={() => setPickerOpen(false)}
          onCompleted={(next) => {
            setConfirmed({
              eventId: next.eventId,
              toBotId: next.toBotId,
              toBotName: next.toBotName,
              targetSessionKey: next.targetSessionKey,
              chatSessionId: next.chatSessionId,
              legacyTaskId: next.legacyTaskId,
            });
          }}
        />
      )}
    </div>
  );
}

export function WorkRouteCapsules({ blocks }: { blocks: ParsedRouteBlock[] }) {
  if (blocks.length === 0) return null;
  return (
    <div data-work-route-capsules="" className="mt-2 space-y-1.5">
      {blocks.map((block, idx) =>
        block.kind === "capsule" ? (
          <RouteCapsuleCard key={`rc-${block.event_id}-${idx}`} block={block} />
        ) : (
          <RouteProposalCard key={`rp-${block.event_id}-${idx}`} block={block} />
        ),
      )}
    </div>
  );
}
