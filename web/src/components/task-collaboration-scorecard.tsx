import { useEffect, useState } from "react";
import { Activity, AlertTriangle, ChevronDown, ChevronRight } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import {
  fetchTaskCollaborationMetrics,
  type TaskCollaborationMetrics,
} from "@/lib/specialists-api";
import { useWorkLocale } from "@/lib/i18n";
import { formatUsd } from "@/lib/usage";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

function fmtRatioPct(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return "–";
  const pct = v * 100;
  return `${Math.max(0, Math.min(100, Math.round(pct)))}%`;
}

function fmtPctPoints(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return "–";
  const clamped = Math.max(0, Math.min(100, v));
  if (clamped > 0 && clamped < 1) {
    return `${Number(clamped.toFixed(1))}%`;
  }
  return `${Math.round(clamped)}%`;
}

function fmtRatio(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return "–";
  return `${v.toFixed(2)}×`;
}

function fmtMs(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return "–";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const sec = Math.round(ms / 1000);
  if (sec < 60) return `${sec}s`;
  const min = Math.floor(sec / 60);
  return `${min}m ${sec % 60}s`;
}

export interface TaskCollaborationScorecardProps {
  taskId: string;
  /** Optional preloaded metrics (useful in tests or embedded headers). */
  initialMetrics?: TaskCollaborationMetrics | null;
  className?: string;
}

/**
 * Compact single-line collapsible collaboration scorecard for Task Detail headers.
 * Collapsed by default to stay de-noised per docs/design.md, while ALWAYS keeping alert
 * badges visible whenever circuit_break_count > 0, ignored_mention_rate > 0, or review_rejections > 0.
 * Expands into a responsive 2×2 grid on 390px mobile viewports (`grid-cols-2 lg:grid-cols-4`).
 */
export function TaskCollaborationScorecard({
  taskId,
  initialMetrics,
  className,
}: TaskCollaborationScorecardProps) {
  const { tx } = useWorkLocale();
  const [metrics, setMetrics] = useState<TaskCollaborationMetrics | null>(initialMetrics ?? null);
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    if (initialMetrics !== undefined) {
      setMetrics(initialMetrics);
      return;
    }
    const ctrl = new AbortController();
    let alive = true;
    fetchTaskCollaborationMetrics(taskId, ctrl.signal)
      .then((res) => {
        if (alive && !ctrl.signal.aborted) setMetrics(res);
      })
      .catch(() => {
        if (alive && !ctrl.signal.aborted) setMetrics(null);
      });
    return () => {
      alive = false;
      ctrl.abort();
    };
  }, [taskId, initialMetrics]);

  if (!metrics) return null;

  const circuitBreaks = metrics.circuit_break_count ?? 0;
  const ignoredMentionRate = metrics.ignored_mention_rate ?? 0;
  const reviewRejections = metrics.review_rejection_count ?? metrics.review_rejections ?? 0;
  const hasAlerts = circuitBreaks > 0 || ignoredMentionRate > 0 || reviewRejections > 0;

  return (
    <div
      data-task-collaboration-scorecard=""
      data-expanded={expanded ? "true" : "false"}
      className={cn(
        "mt-2 rounded-lg border px-2.5 py-1.5 text-xs",
        hasAlerts ? "border-warning/45 bg-warning/5" : "border-border/75 bg-muted/25",
        className,
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          data-scorecard-toggle=""
          aria-expanded={expanded}
          onClick={() => setExpanded((prev) => !prev)}
          className={cn(
            "inline-flex items-center gap-1.5 rounded px-1 py-0.5 text-left font-medium text-foreground transition-colors hover:bg-accent/70 pointer-coarse:min-h-11",
            FOCUS,
          )}
        >
          {expanded ? (
            <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          )}
          <Activity className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
          <span>{tx("协作体检", "Collaboration")}</span>
          <span className="hidden font-mono text-[11px] text-muted-foreground sm:inline tabular-nums">
            ECR {fmtRatio(metrics.effective_concurrency_ratio)} · {tx("税", "Tax")} {fmtPctPoints(metrics.coordination_tax_pct)} · PRR {fmtRatioPct(metrics.peer_resolution_rate)}
          </span>
        </button>

        {/* Alert badges are ALWAYS visible even when collapsed */}
        <div data-scorecard-alerts="" className="flex flex-wrap items-center gap-1.5">
          {circuitBreaks > 0 && (
            <Badge
              variant="destructive"
              data-scorecard-alert="circuit_break"
              className="gap-1 text-[10px] tabular-nums"
            >
              <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
              <span>{tx(`熔断 ${circuitBreaks} 次`, `${circuitBreaks} circuit ${circuitBreaks === 1 ? "break" : "breaks"}`)}</span>
            </Badge>
          )}
          {ignoredMentionRate > 0 && (
            <Badge
              variant="warning"
              data-scorecard-alert="ignored_mention"
              className="gap-1 text-[10px] tabular-nums"
            >
              <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
              <span>{tx(`忽略 @提及 ${fmtRatioPct(ignoredMentionRate)}`, `${fmtRatioPct(ignoredMentionRate)} ignored @mentions`)}</span>
            </Badge>
          )}
          {reviewRejections > 0 && (
            <Badge
              variant="warning"
              data-scorecard-alert="review_rejections"
              className="gap-1 text-[10px] tabular-nums"
            >
              <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
              <span>{tx(`评审退回 ${reviewRejections} 次`, `${reviewRejections} review ${reviewRejections === 1 ? "rejection" : "rejections"}`)}</span>
            </Badge>
          )}
        </div>
      </div>

      {expanded && (
        <div
          data-scorecard-grid=""
          className="mt-2 grid grid-cols-2 gap-2 border-t border-border/60 pt-2 lg:grid-cols-4"
        >
          {/* 1. Speed & Parallelism */}
          <div className="rounded-md border border-border/70 bg-card/80 p-2">
            <div className="text-[10px] font-medium text-muted-foreground">
              {tx("速度与并行", "Speed & Parallel")}
            </div>
            <div className="mt-0.5 font-mono text-sm font-semibold tabular-nums">
              {fmtRatio(metrics.effective_concurrency_ratio)}
            </div>
            <div className="mt-0.5 text-[10px] text-muted-foreground tabular-nums">
              {tx(
                `活跃 ${fmtMs(metrics.active_wall_clock_ms)} · 首派排队 ${fmtMs(metrics.first_worker_queue_ms)}`,
                `Active ${fmtMs(metrics.active_wall_clock_ms)} · Queue ${fmtMs(metrics.first_worker_queue_ms)}`,
              )}
            </div>
          </div>

          {/* 2. Autonomy */}
          <div className="rounded-md border border-border/70 bg-card/80 p-2">
            <div className="text-[10px] font-medium text-muted-foreground">
              {tx("自治与沟通", "Autonomy & Room")}
            </div>
            <div className="mt-0.5 font-mono text-sm font-semibold tabular-nums">
              PRR {fmtRatioPct(metrics.peer_resolution_rate)}
            </div>
            <div className="mt-0.5 text-[10px] text-muted-foreground tabular-nums">
              {tx(
                `消息 ${metrics.room_message_count ?? 0} · 同伴 ${metrics.peer_message_count ?? 0} · P50 ${fmtMs(metrics.mention_to_action_p50_ms)}`,
                `Msgs ${metrics.room_message_count ?? 0} · Peer ${metrics.peer_message_count ?? 0} · P50 ${fmtMs(metrics.mention_to_action_p50_ms)}`,
              )}
            </div>
          </div>

          {/* 3. Quality */}
          <div className="rounded-md border border-border/70 bg-card/80 p-2">
            <div className="text-[10px] font-medium text-muted-foreground">
              {tx("质量与介入", "Quality & Human")}
            </div>
            <div className="mt-0.5 font-mono text-sm font-semibold tabular-nums">
              {fmtRatioPct(metrics.first_pass_rate)}
            </div>
            <div className="mt-0.5 text-[10px] text-muted-foreground tabular-nums">
              {tx(
                `退回 ${reviewRejections} · 快修 ${metrics.total_fast_fix_rounds ?? 0} · 介入 ${metrics.human_interventions ?? 0}`,
                `Rej ${reviewRejections} · Fix ${metrics.total_fast_fix_rounds ?? 0} · Human ${metrics.human_interventions ?? 0}`,
              )}
            </div>
          </div>

          {/* 4. Cost & Cache */}
          <div className="rounded-md border border-border/70 bg-card/80 p-2">
            <div className="text-[10px] font-medium text-muted-foreground">
              {tx("协调税与缓存", "Tax & Cache")}
            </div>
            <div className="mt-0.5 font-mono text-sm font-semibold tabular-nums">
              {fmtPctPoints(metrics.coordination_tax_pct)}
            </div>
            <div className="mt-0.5 text-[10px] text-muted-foreground tabular-nums">
              {tx(
                `缓存 ${fmtRatioPct(metrics.cache_hit_ratio)} · 浪费 ${fmtPctPoints(metrics.wasted_work_pct)} · ${metrics.total_cost_usd != null ? formatUsd(metrics.total_cost_usd) : "–"}`,
                `Cache ${fmtRatioPct(metrics.cache_hit_ratio)} · Waste ${fmtPctPoints(metrics.wasted_work_pct)} · ${metrics.total_cost_usd != null ? formatUsd(metrics.total_cost_usd) : "–"}`,
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
