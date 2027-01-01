import { useMemo } from "react";
import { AlertCircle, Cpu, Database, Zap } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import type {
  LlmTraceDedupStats,
  LlmTraceWaterfallLane,
  LlmTraceWaterfallSpan,
} from "@/lib/api-llm-traces";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export interface LlmTraceWaterfallProps {
  lanes: LlmTraceWaterfallLane[];
  totalDurationMs: number;
  dedupStats?: LlmTraceDedupStats | null;
  selectedRequestId?: string | number | null;
  onSelectSpan: (span: LlmTraceWaterfallSpan, lane: LlmTraceWaterfallLane) => void;
  className?: string;
}

function formatMs(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "0ms";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(ms < 10_000 ? 2 : 1)}s`;
}

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatCompactTokens(tokens: number): string {
  if (!Number.isFinite(tokens) || tokens <= 0) return "0";
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(2)}M`;
  if (tokens >= 1_000) return `${(tokens / 1_000).toFixed(1)}k`;
  return String(Math.round(tokens));
}

function spanToneClass(span: LlmTraceWaterfallSpan, selected: boolean): string {
  if (span.has_error) {
    return selected
      ? "bg-destructive text-destructive-foreground ring-2 ring-destructive/50"
      : "bg-destructive/75 text-destructive-foreground hover:bg-destructive/90";
  }
  if (span.cache_miss) {
    return selected
      ? "bg-warning text-background ring-2 ring-warning/50"
      : "bg-warning/75 text-background hover:bg-warning/90";
  }
  if (span.cache_read_tokens > 0) {
    return selected
      ? "bg-success text-background ring-2 ring-success/50"
      : "bg-success/75 text-background hover:bg-success/90";
  }
  return selected
    ? "bg-primary text-primary-foreground ring-2 ring-primary/50"
    : "bg-primary/75 text-primary-foreground hover:bg-primary/90";
}

/**
 * Multi-Worker Gantt Waterfall Timeline on a shared wall-clock axis.
 */
export function LlmTraceWaterfall({
  lanes,
  totalDurationMs,
  dedupStats,
  selectedRequestId,
  onSelectSpan,
  className,
}: LlmTraceWaterfallProps) {
  const { tx } = useWorkLocale();

  const safeTotalMs = useMemo(() => {
    let maxEnd = totalDurationMs;
    for (const lane of lanes) {
      for (const span of lane.spans) {
        const end = (span.offset_ms || 0) + Math.max(1, span.duration_ms || 0);
        if (end > maxEnd) maxEnd = end;
      }
    }
    return Math.max(1, maxEnd);
  }, [lanes, totalDurationMs]);

  const ticks = useMemo(() => [0, 0.25, 0.5, 0.75, 1].map((p) => ({
    pct: p * 100,
    label: formatMs(safeTotalMs * p),
  })), [safeTotalMs]);

  if (lanes.length === 0) {
    return (
      <div
        data-trace-waterfall-empty=""
        className={cn(
          "flex flex-col items-center justify-center gap-1.5 rounded-lg border border-border/70 bg-card/40 px-4 py-8 text-center text-xs text-muted-foreground",
          className,
        )}
      >
        <Cpu className="h-4 w-4 opacity-70" aria-hidden="true" />
        <p>{tx("暂无多 Worker LLM 请求轨迹。", "No LLM trace spans recorded for this task yet.")}</p>
      </div>
    );
  }

  return (
    <div
      data-trace-waterfall=""
      className={cn("flex flex-col gap-2 rounded-lg border border-border/80 bg-card/50 p-3", className)}
    >
      {/* Legend & dedup summary */}
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
        <div className="flex flex-wrap items-center gap-3 text-muted-foreground">
          <span className="inline-flex items-center gap-1">
            <span className="h-2 w-2 rounded-xs bg-success/80" aria-hidden="true" />
            {tx("缓存命中", "Cache Hit")}
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="h-2 w-2 rounded-xs bg-warning/80" aria-hidden="true" />
            {tx("缓存未命中", "Cache Miss")}
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="h-2 w-2 rounded-xs bg-destructive/80" aria-hidden="true" />
            {tx("错误", "Error")}
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="h-2 w-2 rounded-xs bg-primary/80" aria-hidden="true" />
            {tx("普通请求", "Standard")}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <Badge variant="outline" className="gap-1 font-mono text-[10px] tabular-nums">
            <Zap className="h-2.5 w-2.5" aria-hidden="true" />
            <span>{tx(`总跨度 ${formatMs(safeTotalMs)}`, `Span ${formatMs(safeTotalMs)}`)}</span>
          </Badge>
          {dedupStats && dedupStats.logical_bytes > 0 && (
            <Badge
              variant="secondary"
              data-trace-dedup-stats=""
              title={tx(
                `逻辑 ${formatBytes(dedupStats.logical_bytes)} → 压缩去重后 ${formatBytes(dedupStats.compressed_bytes)}`,
                `Logical ${formatBytes(dedupStats.logical_bytes)} → Stored ${formatBytes(dedupStats.compressed_bytes)}`,
              )}
              className="gap-1 font-mono text-[10px] tabular-nums"
            >
              <Database className="h-2.5 w-2.5 text-primary" aria-hidden="true" />
              <span>
                {tx(
                  `去重节省 ${Math.round(dedupStats.saving_ratio * 100)}%`,
                  `Dedup ${Math.round(dedupStats.saving_ratio * 100)}% saved`,
                )}
              </span>
            </Badge>
          )}
        </div>
      </div>

      {/* Shared wall-clock time axis */}
      <div className="overflow-x-auto">
        <div className="min-w-[440px] space-y-1.5">
          <div className="grid grid-cols-[120px_minmax(0,1fr)] items-center gap-2 text-[10px] text-muted-foreground">
            <span className="truncate font-medium uppercase tracking-wide">
              {tx("Agent 泳道", "Agent Lane")}
            </span>
            <div className="relative h-4 border-b border-border/70 font-mono tabular-nums">
              {ticks.map((tick) => (
                <span
                  key={tick.pct}
                  style={{ left: `${tick.pct}%` }}
                  className={cn(
                    "absolute top-0 -translate-x-1/2",
                    tick.pct === 0 && "translate-x-0",
                    tick.pct === 100 && "-translate-x-full",
                  )}
                >
                  {tick.label}
                </span>
              ))}
            </div>
          </div>

          {lanes.map((lane) => (
            <div
              key={lane.agent_id}
              data-trace-lane={lane.agent_id}
              className="grid grid-cols-[120px_minmax(0,1fr)] items-center gap-2"
            >
              <div className="min-w-0 pr-1">
                <div className="flex items-center gap-1">
                  {lane.parent_agent_id && (
                    <span className="text-[10px] text-muted-foreground" aria-hidden="true">└</span>
                  )}
                  <span
                    className="truncate text-[11px] font-medium text-foreground"
                    title={`${lane.label} (${lane.agent_id})`}
                  >
                    {lane.label || lane.agent_id}
                  </span>
                </div>
                <span className="block truncate font-mono text-[10px] text-muted-foreground">
                  {lane.role} · {lane.spans.length}
                </span>
              </div>

              <div className="relative h-7 rounded-md bg-muted/40">
                {/* Vertical guide lines */}
                {[25, 50, 75].map((pct) => (
                  <span
                    key={pct}
                    aria-hidden="true"
                    style={{ left: `${pct}%` }}
                    className="pointer-events-none absolute inset-y-0 w-px bg-border/50"
                  />
                ))}

                {lane.spans.map((span) => {
                  const leftPct = Math.max(0, Math.min(98, (span.offset_ms / safeTotalMs) * 100));
                  const rawWidthPct = (Math.max(1, span.duration_ms) / safeTotalMs) * 100;
                  const widthPct = Math.max(2, Math.min(100 - leftPct, rawWidthPct));
                  const ttfbPct =
                    span.ttfb_ms && span.duration_ms > 0
                      ? Math.max(0, Math.min(100, (span.ttfb_ms / span.duration_ms) * 100))
                      : 0;
                  const selected =
                    selectedRequestId !== null
                    && selectedRequestId !== undefined
                    && String(selectedRequestId) === String(span.request_id);
                  const toolsText = span.tool_names.length > 0 ? ` · ${span.tool_names.slice(0, 3).join(", ")}` : "";
                  const title = `T${span.turn_index} · ${span.model} · ${formatMs(span.duration_ms)}${
                    span.ttfb_ms ? ` (TTFB ${formatMs(span.ttfb_ms)})` : ""
                  } · in:${formatCompactTokens(span.input_tokens)} out:${formatCompactTokens(span.output_tokens)} cr:${formatCompactTokens(span.cache_read_tokens)}${toolsText}`;

                  return (
                    <button
                      key={String(span.request_id)}
                      type="button"
                      data-trace-span={String(span.request_id)}
                      aria-pressed={selected}
                      title={title}
                      onClick={() => onSelectSpan(span, lane)}
                      style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
                      className={cn(
                        "absolute top-1 h-5 overflow-hidden rounded px-1 text-left font-mono text-[10px] leading-5 transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                        spanToneClass(span, selected),
                      )}
                    >
                      {ttfbPct > 0 && (
                        <span
                          aria-hidden="true"
                          style={{ width: `${ttfbPct}%` }}
                          className="pointer-events-none absolute inset-y-0 left-0 bg-black/20"
                        />
                      )}
                      <span className="relative z-10 inline-flex items-center gap-0.5 truncate">
                        {span.has_error && <AlertCircle className="h-2.5 w-2.5 shrink-0" aria-hidden="true" />}
                        <span>T{span.turn_index}</span>
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
