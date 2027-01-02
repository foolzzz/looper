import { useEffect, useState } from "react";
import { AlertTriangle, Gauge, GitCompare, Info, MessagesSquare, ShieldCheck, Wallet } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import {
  fetchCollaborationOverview,
  type CollaborationModeGroup,
  type CollaborationOverviewMetrics,
} from "@/lib/specialists-api";
import { useLocale, type Locale } from "@/lib/i18n";
import { formatUsd } from "@/lib/usage";
import { cn } from "@/lib/utils";

const LOW_SAMPLE_THRESHOLD = 10;
const DAY_OPTIONS = [7, 14, 30] as const;

function formatRatioPercent(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "–";
  const pct = value * 100;
  return `${Math.max(0, Math.min(100, Math.round(pct)))}%`;
}

function formatPctPoints(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "–";
  const clamped = Math.max(0, Math.min(100, value));
  if (clamped > 0 && clamped < 1) {
    return `${Number(clamped.toFixed(1))}%`;
  }
  return `${Math.round(clamped)}%`;
}

function formatRatio(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "–";
  return `${value.toFixed(2)}×`;
}

function formatDurationMs(ms: number | null | undefined, locale: Locale): string {
  if (ms == null || !Number.isFinite(ms)) return "–";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const sec = Math.round(ms / 1000);
  if (sec < 60) return locale === "zh" ? `${sec} 秒` : `${sec} s`;
  const min = Math.floor(sec / 60);
  if (min < 60) return locale === "zh" ? `${min} 分钟` : `${min} min`;
  const h = Math.floor(min / 60);
  const rem = min % 60;
  return locale === "zh" ? `${h} 小时 ${rem} 分钟` : `${h} h ${rem} min`;
}

function toPercentWidth(value: number | null | undefined, max = 100): number {
  if (value == null || !Number.isFinite(value) || max <= 0) return 0;
  return Math.max(0, Math.min(100, Math.round((value / max) * 100)));
}

function toRatioPercentWidth(value: number | null | undefined): number {
  if (value == null || !Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(100, Math.round(value * 100)));
}

function ComparisonRow({
  label,
  employeeText,
  plannerText,
  employeePct,
  plannerPct,
}: {
  label: string;
  employeeText: string;
  plannerText: string;
  employeePct: number;
  plannerPct: number;
}) {
  return (
    <tr className="border-t border-border/60">
      <td className="py-2 pr-3 text-xs font-medium text-foreground">{label}</td>
      <td className="py-2 pr-3">
        <div className="flex items-center gap-2">
          <div className="h-1.5 w-16 overflow-hidden rounded-full bg-muted sm:w-24">
            <div className="h-full rounded-full bg-primary" style={{ width: `${employeePct}%` }} />
          </div>
          <span className="font-mono text-xs tabular-nums text-foreground">{employeeText}</span>
        </div>
      </td>
      <td className="py-2">
        <div className="flex items-center gap-2">
          <div className="h-1.5 w-16 overflow-hidden rounded-full bg-muted sm:w-24">
            <div className="h-full rounded-full bg-muted-foreground/60" style={{ width: `${plannerPct}%` }} />
          </div>
          <span className="font-mono text-xs tabular-nums text-muted-foreground">{plannerText}</span>
        </div>
      </td>
    </tr>
  );
}

function ModeComparisonTable({
  employee,
  planner,
}: {
  employee?: CollaborationModeGroup | null;
  planner?: CollaborationModeGroup | null;
}) {
  const { tx } = useLocale();
  if (!employee && !planner) return null;
  const maxEcr = Math.max(
    employee?.effective_concurrency_ratio ?? 0,
    planner?.effective_concurrency_ratio ?? 0,
    3,
  );
  return (
    <div
      data-collaboration-mode-comparison=""
      className="rounded-lg border border-border/80 bg-muted/20 p-3.5"
    >
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
          <GitCompare className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
          <span>{tx("执行模式对比：employee vs planner", "Mode comparison: employee vs planner")}</span>
        </div>
        <div className="flex items-center gap-2 text-[11px] text-muted-foreground tabular-nums">
          <span className="inline-flex items-center gap-1">
            <span className="h-2 w-2 rounded-full bg-primary" aria-hidden="true" />
            employee (n={employee?.sample_size ?? 0})
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="h-2 w-2 rounded-full bg-muted-foreground/60" aria-hidden="true" />
            planner (n={planner?.sample_size ?? 0})
          </span>
        </div>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[360px] text-left">
          <thead>
            <tr className="text-[11px] text-muted-foreground">
              <th className="pb-1.5 pr-3 font-medium">{tx("维度指标", "Metric")}</th>
              <th className="pb-1.5 pr-3 font-medium">employee</th>
              <th className="pb-1.5 font-medium">planner</th>
            </tr>
          </thead>
          <tbody>
            <ComparisonRow
              label={tx("有效并发度 (ECR)", "Effective Concurrency (ECR)")}
              employeeText={formatRatio(employee?.effective_concurrency_ratio)}
              plannerText={formatRatio(planner?.effective_concurrency_ratio)}
              employeePct={toPercentWidth(employee?.effective_concurrency_ratio, maxEcr)}
              plannerPct={toPercentWidth(planner?.effective_concurrency_ratio, maxEcr)}
            />
            <ComparisonRow
              label={tx("协调税占比", "Coordination tax")}
              employeeText={formatPctPoints(employee?.coordination_tax_pct)}
              plannerText={formatPctPoints(planner?.coordination_tax_pct)}
              employeePct={toPercentWidth(employee?.coordination_tax_pct, 100)}
              plannerPct={toPercentWidth(planner?.coordination_tax_pct, 100)}
            />
            <ComparisonRow
              label={tx("同伴闭环率 (PRR)", "Peer resolution (PRR)")}
              employeeText={formatRatioPercent(employee?.peer_resolution_rate)}
              plannerText={formatRatioPercent(planner?.peer_resolution_rate)}
              employeePct={toRatioPercentWidth(employee?.peer_resolution_rate)}
              plannerPct={toRatioPercentWidth(planner?.peer_resolution_rate)}
            />
            <ComparisonRow
              label={tx("缓存命中率", "Cache hit ratio")}
              employeeText={formatRatioPercent(employee?.cache_hit_ratio)}
              plannerText={formatRatioPercent(planner?.cache_hit_ratio)}
              employeePct={toRatioPercentWidth(employee?.cache_hit_ratio)}
              plannerPct={toRatioPercentWidth(planner?.cache_hit_ratio)}
            />
            <ComparisonRow
              label={tx("均摊成本", "Avg cost")}
              employeeText={employee?.avg_cost_usd != null ? formatUsd(employee.avg_cost_usd) : "–"}
              plannerText={planner?.avg_cost_usd != null ? formatUsd(planner.avg_cost_usd) : "–"}
              employeePct={
                employee?.avg_cost_usd != null
                  ? toPercentWidth(
                      employee.avg_cost_usd,
                      Math.max(employee.avg_cost_usd, planner?.avg_cost_usd ?? 0, 1),
                    )
                  : 0
              }
              plannerPct={
                planner?.avg_cost_usd != null
                  ? toPercentWidth(
                      planner.avg_cost_usd,
                      Math.max(employee?.avg_cost_usd ?? 0, planner.avg_cost_usd, 1),
                    )
                  : 0
              }
            />
          </tbody>
        </table>
      </div>
    </div>
  );
}

export interface CollaborationMetricsSectionProps {
  projectId?: string;
  defaultDays?: (typeof DAY_OPTIONS)[number];
  className?: string;
}

/**
 * 4-Dimension Multi-Agent Collaboration Overview for Dashboard / Metrics page.
 * Shows 4 non-duplicate KPI cards (Delivery Speed / Collaboration Autonomy / Quality / Cost Efficiency),
 * employee vs planner comparison bar/table, and low-sample-size notice (`n < 10`).
 */
export function CollaborationMetricsSection({
  projectId,
  defaultDays = 7,
  className,
}: CollaborationMetricsSectionProps) {
  const { locale, tx } = useLocale();
  const [days, setDays] = useState<number>(defaultDays);
  const [data, setData] = useState<CollaborationOverviewMetrics | null>(null);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const ctrl = new AbortController();
    let alive = true;
    setLoading(true);
    setError("");
    fetchCollaborationOverview({ days, ...(projectId ? { project_id: projectId } : {}) }, ctrl.signal)
      .then((res) => {
        if (!alive || ctrl.signal.aborted) return;
        if (res === null) {
          setUnavailable(true);
          setData(null);
        } else {
          setUnavailable(false);
          setData(res);
        }
      })
      .catch((err) => {
        if (!alive || ctrl.signal.aborted) return;
        setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (alive && !ctrl.signal.aborted) setLoading(false);
      });
    return () => {
      alive = false;
      ctrl.abort();
    };
  }, [days, projectId]);

  const heading = tx("多 Agent 协作效率（4 维）", "Multi-Agent Collaboration (4D)");
  const sampleSize = data?.sample_size ?? 0;
  const lowSample = Boolean(data && sampleSize > 0 && sampleSize < LOW_SAMPLE_THRESHOLD);
  const summary = data?.summary;

  return (
    <section
      aria-label={heading}
      data-collaboration-metrics-section=""
      className={cn("rounded-lg border border-border bg-card px-5 py-4", className)}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-sm font-semibold">{heading}</h2>
          {data && (
            <Badge variant="outline" className="font-mono text-[11px] tabular-nums">
              n={sampleSize}
            </Badge>
          )}
        </div>
        <div className="inline-flex items-center gap-1 rounded-md border border-border/80 bg-background p-0.5">
          {DAY_OPTIONS.map((d) => (
            <button
              key={d}
              type="button"
              aria-pressed={days === d}
              onClick={() => setDays(d)}
              className={cn(
                "rounded px-2 py-0.5 text-xs font-medium transition-colors pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                days === d
                  ? "bg-primary/15 text-primary"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              {tx(`近 ${d} 天`, `${d}d`)}
            </button>
          ))}
        </div>
      </div>

      <div className="mt-3 space-y-3">
        {error && (
          <p role="alert" className="text-xs text-destructive">
            {tx(`协作指标加载失败：${error}`, `Failed to load collaboration metrics: ${error}`)}
          </p>
        )}

        {loading && !data ? (
          <p className="text-xs text-muted-foreground">{tx("读取协作指标中…", "Loading collaboration metrics…")}</p>
        ) : unavailable || !data || sampleSize === 0 ? (
          <div
            data-collaboration-empty=""
            className="rounded-lg border border-dashed border-border/80 bg-muted/20 px-4 py-5 text-center text-xs text-muted-foreground"
          >
            {unavailable
              ? tx(
                  "当前服务端暂未启用 4 维协作指标接口，待采集就绪后自动展示。",
                  "4-dimension collaboration metrics are not enabled on this server yet.",
                )
              : tx(
                  `近 ${days} 天暂无多 Agent 协作样本数据。`,
                  `No multi-agent collaboration samples in the last ${days} days.`,
                )}
          </div>
        ) : (
          <>
            {lowSample && (
              <div
                role="status"
                data-low-sample-notice=""
                className="flex items-start gap-2 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-xs text-warning"
              >
                <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>
                  {tx(
                    `当前样本量偏少（n=${sampleSize} < ${LOW_SAMPLE_THRESHOLD}），各项百分比与模式对比仅供参考。`,
                    `Low sample size (n=${sampleSize} < ${LOW_SAMPLE_THRESHOLD}); ratios and mode comparisons are directional only.`,
                  )}
                </span>
              </div>
            )}

            {/* 4 non-duplicate KPI cards */}
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
              {/* 1. Delivery Speed */}
              <div data-kpi-card="delivery_speed" className="rounded-lg border border-border px-4 py-3">
                <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
                  <span>{tx("交付速度与并发", "Delivery Speed")}</span>
                  <Gauge className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                </div>
                <p className="mt-1 text-xl font-bold tabular-nums text-foreground">
                  {formatRatio(summary?.effective_concurrency_ratio)}
                </p>
                <p className="mt-0.5 text-[11px] text-muted-foreground">
                  {tx(
                    `有效并发度 · @响应 P50 ${formatDurationMs(summary?.mention_to_action_p50_ms, locale)}`,
                    `ECR · Mention-to-action P50 ${formatDurationMs(summary?.mention_to_action_p50_ms, locale)}`,
                  )}
                </p>
                <p className="mt-0.5 text-[11px] text-muted-foreground">
                  {tx(
                    `活跃墙钟均耗时 ${formatDurationMs(summary?.avg_active_wall_clock_ms, locale)}`,
                    `Avg active wall clock ${formatDurationMs(summary?.avg_active_wall_clock_ms, locale)}`,
                  )}
                </p>
              </div>

              {/* 2. Collaboration Autonomy */}
              <div data-kpi-card="autonomy" className="rounded-lg border border-border px-4 py-3">
                <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
                  <span>{tx("协作自治度", "Collaboration Autonomy")}</span>
                  <MessagesSquare className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                </div>
                <p className="mt-1 text-xl font-bold tabular-nums text-foreground">
                  {formatRatioPercent(summary?.peer_resolution_rate)}
                </p>
                <p className="mt-0.5 text-[11px] text-muted-foreground">
                  {tx(
                    `同伴闭环率 (PRR) · 同伴消息 ${summary?.peer_message_count ?? 0} 条`,
                    `Peer Resolution Rate · ${summary?.peer_message_count ?? 0} peer msgs`,
                  )}
                </p>
                <p className="mt-0.5 text-[11px] text-muted-foreground">
                  {tx(
                    `均房间消息 ${summary?.avg_room_messages != null ? summary.avg_room_messages.toFixed(1) : "–"} 条/任务`,
                    `Avg ${summary?.avg_room_messages != null ? summary.avg_room_messages.toFixed(1) : "–"} room msgs/task`,
                  )}
                </p>
              </div>

              {/* 3. Quality */}
              <div data-kpi-card="quality" className="rounded-lg border border-border px-4 py-3">
                <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
                  <span>{tx("协作质量与摩擦", "Quality & Friction")}</span>
                  {(summary?.circuit_break_count ?? 0) > 0 ? (
                    <AlertTriangle className="h-3.5 w-3.5 text-warning" aria-hidden="true" />
                  ) : (
                    <ShieldCheck className="h-3.5 w-3.5 text-success" aria-hidden="true" />
                  )}
                </div>
                <p className="mt-1 text-xl font-bold tabular-nums text-foreground">
                  {formatRatioPercent(summary?.first_pass_rate)}
                </p>
                <p className="mt-0.5 text-[11px] text-muted-foreground">
                  {tx(
                    `一次通过率 · 熔断 ${summary?.circuit_break_count ?? 0} 次`,
                    `First-pass · ${summary?.circuit_break_count ?? 0} circuit breaks`,
                  )}
                </p>
                <p className="mt-0.5 text-[11px] text-muted-foreground">
                  {tx(
                    `评审退回 ${summary?.review_rejection_count ?? 0} · 人工介入 ${summary?.avg_human_interventions != null ? summary.avg_human_interventions.toFixed(1) : "–"}/任务`,
                    `Rejections ${summary?.review_rejection_count ?? 0} · Human ${summary?.avg_human_interventions != null ? summary.avg_human_interventions.toFixed(1) : "–"}/task`,
                  )}
                </p>
              </div>

              {/* 4. Cost Efficiency */}
              <div data-kpi-card="cost_efficiency" className="rounded-lg border border-border px-4 py-3">
                <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
                  <span>{tx("成本与协调税", "Cost Efficiency")}</span>
                  <Wallet className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                </div>
                <p className="mt-1 text-xl font-bold tabular-nums text-foreground">
                  {formatPctPoints(summary?.coordination_tax_pct)}
                </p>
                <p className="mt-0.5 text-[11px] text-muted-foreground">
                  {tx(
                    `协调税占比 · 缓存命中 ${formatRatioPercent(summary?.cache_hit_ratio)}`,
                    `Coordination tax · Cache hit ${formatRatioPercent(summary?.cache_hit_ratio)}`,
                  )}
                </p>
                <p className="mt-0.5 text-[11px] text-muted-foreground">
                  {tx(
                    `返工浪费 ${formatPctPoints(summary?.wasted_work_pct)} · 均摊 ${summary?.avg_cost_usd != null ? formatUsd(summary.avg_cost_usd) : "–"}`,
                    `Wasted ${formatPctPoints(summary?.wasted_work_pct)} · Avg ${summary?.avg_cost_usd != null ? formatUsd(summary.avg_cost_usd) : "–"}`,
                  )}
                </p>
              </div>
            </div>

            <ModeComparisonTable employee={data.by_mode?.employee} planner={data.by_mode?.planner} />
          </>
        )}
      </div>
    </section>
  );
}
