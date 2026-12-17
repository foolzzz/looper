import { useCallback, useEffect, useMemo, useRef, useState, type MouseEvent as ReactMouseEvent } from "react";
import { AlertTriangle, ExternalLink, Folder, Loader2, RefreshCw, Search, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CostGuardSummary } from "@/components/cost-guard-summary";
import { isPlainClick } from "@/components/work-row";
import type { Overview } from "@/lib/api";
import {
  budgetRatio,
  cacheHitRate,
  fetchCostsAnalytics,
  formatTokens,
  type CostsAnalyticsParams,
  type CostsAnalyticsPeriod,
  type CostsAnalyticsResponse,
  type CostsAnalyticsSortBy,
  type ProjectSpendRow,
  type SpendMetrics,
  type TaskSpendRow,
} from "@/lib/api-costs-analytics";
import { useLocale, type Locale } from "@/lib/i18n";
import { formatUsd } from "@/lib/usage";
import { cn } from "@/lib/utils";
import { workProjectSub, workTaskSub } from "@/lib/work";

export interface TokenSpendAnalyticsProps {
  fixedProjectId?: string;
  fixedProjectName?: string;
  onNavigate?: (target: string) => void;
  fallbackTodaySpend?: Overview["spend_today"];
  showCostGuard?: boolean;
  defaultPeriod?: CostsAnalyticsPeriod;
  onPeriodChange?: (period: PeriodMode) => void;
}

type PeriodMode = CostsAnalyticsPeriod | "custom";

const PERIOD_PRESETS: readonly { id: CostsAnalyticsPeriod; zh: string; en: string }[] = [
  { id: "today", zh: "今日", en: "Today" },
  { id: "24h", zh: "近 24 小时", en: "Last 24h" },
  { id: "7d", zh: "近 7 天", en: "Last 7d" },
  { id: "30d", zh: "近 30 天", en: "Last 30d" },
  { id: "this_month", zh: "本月", en: "This month" },
  { id: "all", zh: "全部", en: "All time" },
];

const SORT_OPTIONS: readonly { id: CostsAnalyticsSortBy; zh: string; en: string }[] = [
  { id: "cost", zh: "按花费", en: "By spend" },
  { id: "tokens", zh: "按 Token", en: "By tokens" },
  { id: "runs", zh: "按运行次数", en: "By runs" },
  { id: "recent", zh: "按最近活跃", en: "Most recent" },
];

const PAGE_LIMIT = 50;

const TASK_STATUS_VARIANT: Record<string, "default" | "success" | "warning" | "destructive" | "outline"> = {
  running: "default",
  executing: "default",
  assigned: "default",
  pending: "warning",
  stopped: "warning",
  waiting_user: "warning",
  awaiting_budget: "warning",
  waiting: "outline",
  completed: "success",
  failed: "destructive",
  cancelled: "outline",
};

function taskStatusText(status: string, locale: Locale): string {
  if (locale === "zh") {
    switch (status) {
      case "init":
      case "draft":
        return "草稿";
      case "pending":
      case "queued":
        return "排队中";
      case "assigned":
        return "已分配";
      case "running":
        return "运行中";
      case "executing":
        return "执行中";
      case "waiting":
        return "等待中";
      case "waiting_user":
        return "等你回复";
      case "awaiting_budget":
        return "等你决定花费";
      case "completed":
        return "已完成";
      case "failed":
        return "失败";
      case "stopped":
        return "已停止";
      case "cancelled":
        return "已取消";
      default:
        return status;
    }
  }
  switch (status) {
    case "waiting_user":
      return "Waiting for you";
    case "awaiting_budget":
      return "Awaiting budget";
    default:
      return status.replace(/_/g, " ");
  }
}

function localDateIso(offsetDays = 0): string {
  const date = new Date();
  date.setDate(date.getDate() + offsetDays);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function sharePercent(part: number, whole: number): number {
  if (!Number.isFinite(whole) || whole <= 0 || !Number.isFinite(part) || part <= 0) return 0;
  return Math.min(100, Math.round((part / whole) * 100));
}

function FallbackTodaySpend({
  spend,
  showCostGuard,
}: {
  spend: Overview["spend_today"];
  showCostGuard: boolean;
}) {
  const { tx } = useLocale();
  return (
    <div>
      <p className="flex flex-wrap items-baseline gap-x-4 gap-y-1 text-sm">
        <span>
          <span className="text-lg font-semibold tabular-nums">{formatUsd(spend.provider_priced_usd)}</span>{" "}
          <span className="text-muted-foreground">{tx("按量计费", "provider-priced")}</span>
        </span>
        <span>
          <span className="text-lg font-semibold tabular-nums">{formatUsd(spend.equivalent_usd)}</span>{" "}
          <span className="text-muted-foreground">{tx("订阅折算", "subscription equivalent")}</span>
        </span>
      </p>
      <p className="mt-2 text-xs text-muted-foreground">
        {tx(
          "按量计费为实际支出：使用 API Key 运行并按供应商价格计费。订阅折算为运行时自带登录消耗按 API 单价折算的参考值，不计入实际账单。",
          "Provider-priced is money: API-key runs at their provider's prices. The subscription equivalent is what a runtime's own login used, at API prices; it is not billed.",
        )}
      </p>
      {spend.unpriced_runs > 0 && (
        <p className="mt-1 text-xs text-warning">
          {tx(
            `未计价运行：${spend.unpriced_runs} 次（结束时未记录花费：无结果或该模型暂无价格）`,
            `Unpriced runs: ${spend.unpriced_runs} (ended without a cost: no result, or no price for their model)`,
          )}
        </p>
      )}
      {showCostGuard && <CostGuardSummary />}
    </div>
  );
}

function KpiStrip({ total }: { total: SpendMetrics }) {
  const { tx } = useLocale();
  const hitRate = cacheHitRate(total.cache_hit_read_tokens, total.cache_hit_prompt_tokens);

  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4" data-analytics-kpi="">
      <div className="rounded-lg border border-border bg-card px-3.5 py-3">
        <p className="text-xs text-muted-foreground">{tx("总 Token", "Total tokens")}</p>
        <p
          className="mt-1 text-xl font-semibold tabular-nums text-foreground"
          title={total.total_tokens.toLocaleString("en-US")}
        >
          {formatTokens(total.total_tokens)}
        </p>
        <p className="mt-1 text-[11px] leading-snug tabular-nums text-muted-foreground">
          {tx(
            `输入 ${formatTokens(total.input_tokens)} · 缓存读 ${formatTokens(total.cache_read_tokens)}${hitRate ? ` (${hitRate})` : ""} · 缓存写 ${formatTokens(total.cache_creation_tokens)} · 输出 ${formatTokens(total.output_tokens)}`,
            `In ${formatTokens(total.input_tokens)} · Cache read ${formatTokens(total.cache_read_tokens)}${hitRate ? ` (${hitRate})` : ""} · Cache write ${formatTokens(total.cache_creation_tokens)} · Out ${formatTokens(total.output_tokens)}`,
          )}
        </p>
      </div>

      <div className="rounded-lg border border-border bg-card px-3.5 py-3">
        <p className="text-xs text-muted-foreground">{tx("按量计费", "Provider-priced")}</p>
        <p className="mt-1 text-xl font-semibold tabular-nums text-foreground">
          {formatUsd(total.provider_priced_usd)}
        </p>
        <p className="mt-1 text-[11px] text-muted-foreground">
          {tx("实际 API 计费支出", "Billed provider-priced API-key spend")}
        </p>
      </div>

      <div className="rounded-lg border border-border bg-card px-3.5 py-3">
        <p className="text-xs text-muted-foreground">{tx("订阅折算", "Subscription equivalent")}</p>
        <p className="mt-1 text-xl font-semibold tabular-nums text-foreground">
          {formatUsd(total.equivalent_usd)}
        </p>
        <p className="mt-1 text-[11px] tabular-nums text-muted-foreground">
          {tx(
            `合计折算 ${formatUsd(total.total_usd)}`,
            `Combined total ${formatUsd(total.total_usd)}`,
          )}
        </p>
      </div>

      <div className="rounded-lg border border-border bg-card px-3.5 py-3">
        <p className="text-xs text-muted-foreground">{tx("运行次数", "Runs")}</p>
        <div className="mt-1 flex flex-wrap items-center gap-2">
          <span className="text-xl font-semibold tabular-nums text-foreground">
            {total.runs.toLocaleString("en-US")}
          </span>
          {total.running > 0 && (
            <Badge variant="default" className="tabular-nums">
              {tx(`${total.running} 运行中`, `${total.running} running`)}
            </Badge>
          )}
        </div>
        {total.unpriced_runs > 0 ? (
          <p className="mt-1 flex items-center gap-1 text-[11px] text-warning">
            <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
            <span>
              {tx(`未计价运行：${total.unpriced_runs} 次`, `Unpriced runs: ${total.unpriced_runs}`)}
            </span>
          </p>
        ) : (
          <p className="mt-1 text-[11px] text-muted-foreground">
            {total.cache_reported_runs > 0 && hitRate
              ? tx(`缓存命中率 ${hitRate}`, `Cache hit rate ${hitRate}`)
              : tx("所有已完成运行均已计价", "All completed runs priced")}
          </p>
        )}
      </div>
    </div>
  );
}

function ProjectRollupSection({
  projects,
  unassigned,
  basisTotal,
  selectedProjectId,
  onSelectProject,
  onNavigate,
}: {
  projects: ProjectSpendRow[];
  unassigned: SpendMetrics;
  basisTotal: SpendMetrics;
  selectedProjectId: string | null;
  onSelectProject: (projectId: string | null) => void;
  onNavigate?: (target: string) => void;
}) {
  const { tx } = useLocale();
  const useTokenShare = basisTotal.total_usd <= 0 && basisTotal.total_tokens > 0;
  const openProjectLink = (event: ReactMouseEvent<HTMLAnchorElement>, projectId: string) => {
    event.stopPropagation();
    if (!onNavigate || !isPlainClick(event)) return;
    event.preventDefault();
    onNavigate(workProjectSub(projectId));
  };

  return (
    <div className="space-y-2" data-analytics-projects="">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="text-xs font-semibold text-foreground">{tx("按项目汇总", "By project")}</h3>
        <span className="text-xs text-muted-foreground">
          {tx("点击项目筛选下方任务明细", "Click a project to filter tasks below")}
        </span>
      </div>
      {projects.length === 0 && unassigned.runs === 0 ? (
        <p className="rounded-lg border border-border/70 bg-muted/20 px-3.5 py-3 text-xs text-muted-foreground">
          {tx("该时间段内暂无项目花费记录。", "No project spend recorded in this period.")}
        </p>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-border bg-card">
          <table className="w-full min-w-[38rem] border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-border bg-muted/30 text-muted-foreground">
                <th scope="col" className="px-3 py-2 font-medium">{tx("项目", "Project")}</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">{tx("任务数", "Tasks")}</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">{tx("运行", "Runs")}</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">{tx("Token", "Tokens")}</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">{tx("花费与占比", "Spend & share")}</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">{tx("单任务上限", "Per-task cap")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border/70">
              {projects.map((project) => {
                const selected = selectedProjectId === project.project_id;
                const displayName = project.project_name || project.project_id;
                const pct = useTokenShare
                  ? sharePercent(project.total_tokens, basisTotal.total_tokens)
                  : sharePercent(project.total_usd, basisTotal.total_usd);
                return (
                  <tr
                    key={project.project_id}
                    data-project-row={project.project_id}
                    onClick={() => onSelectProject(selected ? null : project.project_id)}
                    className={cn(
                      "cursor-pointer transition-colors hover:bg-accent/40",
                      selected && "bg-primary/10",
                    )}
                  >
                    <td className="px-3 py-2">
                      <div className="flex items-center gap-1.5">
                        <button
                          type="button"
                          aria-pressed={selected}
                          onClick={(event) => {
                            event.stopPropagation();
                            onSelectProject(selected ? null : project.project_id);
                          }}
                          className="inline-flex min-w-0 max-w-[14rem] items-center gap-1.5 rounded-sm text-left font-medium text-foreground hover:text-primary focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                        >
                          <Folder className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                          <span className="truncate" title={displayName}>{displayName}</span>
                        </button>
                        <a
                          href={`#work/${workProjectSub(project.project_id)}`}
                          onClick={(event) => openProjectLink(event, project.project_id)}
                          aria-label={tx(`打开项目 ${displayName}`, `Open project ${displayName}`)}
                          title={tx("在工作台中打开项目", "Open project in Work")}
                          className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                        >
                          <ExternalLink className="h-3 w-3" aria-hidden="true" />
                        </a>
                      </div>
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums text-foreground">{project.tasks_count}</td>
                    <td className="px-3 py-2 text-right tabular-nums text-foreground">
                      {project.runs}
                      {project.running > 0 && (
                        <span className="ml-1 text-[10px] text-primary">
                          ({project.running})
                        </span>
                      )}
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums">
                      <div className="font-medium text-foreground">{formatTokens(project.total_tokens)}</div>
                      <div className="text-[11px] text-muted-foreground">
                        {tx(
                          `入 ${formatTokens(project.input_tokens)} · 读 ${formatTokens(project.cache_read_tokens)} · 出 ${formatTokens(project.output_tokens)}`,
                          `In ${formatTokens(project.input_tokens)} · Read ${formatTokens(project.cache_read_tokens)} · Out ${formatTokens(project.output_tokens)}`,
                        )}
                      </div>
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums">
                      <div className="font-medium text-foreground">
                        {formatUsd(project.provider_priced_usd)}
                        {project.equivalent_usd > 0 && (
                          <span className="ml-1.5 font-normal text-muted-foreground">
                            + {tx("订阅", "sub")} {formatUsd(project.equivalent_usd)}
                          </span>
                        )}
                      </div>
                      <div className="mt-1 flex items-center justify-end gap-1.5">
                        <div className="h-1.5 w-16 overflow-hidden rounded-full bg-muted">
                          <div
                            className="h-full rounded-full bg-primary/70"
                            style={{ width: `${pct}%` }}
                          />
                        </div>
                        <span className="w-8 text-right text-[11px] text-muted-foreground">{pct}%</span>
                      </div>
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums text-muted-foreground">
                      {project.project_task_budget_usd != null ? formatUsd(project.project_task_budget_usd) : "—"}
                    </td>
                  </tr>
                );
              })}
              {unassigned.runs > 0 && (
                <tr data-project-unassigned="" className="bg-muted/20 text-muted-foreground">
                  <td className="px-3 py-2 font-medium">
                    {tx("前台管家 / 未归属项目", "Manager / Unassigned")}
                  </td>
                  <td className="px-3 py-2 text-right tabular-nums">—</td>
                  <td className="px-3 py-2 text-right tabular-nums">{unassigned.runs}</td>
                  <td className="px-3 py-2 text-right tabular-nums">
                    <div>{formatTokens(unassigned.total_tokens)}</div>
                    <div className="text-[11px]">
                      {tx(
                        `入 ${formatTokens(unassigned.input_tokens)} · 读 ${formatTokens(unassigned.cache_read_tokens)} · 出 ${formatTokens(unassigned.output_tokens)}`,
                        `In ${formatTokens(unassigned.input_tokens)} · Read ${formatTokens(unassigned.cache_read_tokens)} · Out ${formatTokens(unassigned.output_tokens)}`,
                      )}
                    </div>
                  </td>
                  <td className="px-3 py-2 text-right tabular-nums">
                    <div>
                      {formatUsd(unassigned.provider_priced_usd)}
                      {unassigned.equivalent_usd > 0 && (
                        <span className="ml-1.5">
                          + {tx("订阅", "sub")} {formatUsd(unassigned.equivalent_usd)}
                        </span>
                      )}
                    </div>
                    <div className="text-[11px]">
                      {useTokenShare
                        ? `${sharePercent(unassigned.total_tokens, basisTotal.total_tokens)}%`
                        : `${sharePercent(unassigned.total_usd, basisTotal.total_usd)}%`}
                    </div>
                  </td>
                  <td className="px-3 py-2 text-right">—</td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function TaskBudgetMeter({ task }: { task: TaskSpendRow }) {
  const { tx } = useLocale();
  const ratio = budgetRatio(task.all_time_spent_usd, task.task_budget_usd);
  if (task.task_budget_usd == null || ratio == null) return null;
  const pct = Math.round(ratio * 100);
  const clamped = Math.min(100, pct);
  const tone =
    ratio >= 1
      ? "bg-destructive"
      : ratio >= 0.8
        ? "bg-warning"
        : "bg-primary";
  const textTone =
    ratio >= 1
      ? "text-destructive"
      : ratio >= 0.8
        ? "text-warning"
        : "text-muted-foreground";

  return (
    <div className="mt-1.5 space-y-1" data-task-budget-meter={task.task_id}>
      <div className={cn("flex items-center justify-between gap-2 text-[11px] tabular-nums", textTone)}>
        <span>
          {tx(
            `累计已花 ${formatUsd(task.all_time_spent_usd)} / 上限 ${formatUsd(task.task_budget_usd)}`,
            `Total spent ${formatUsd(task.all_time_spent_usd)} / Cap ${formatUsd(task.task_budget_usd)}`,
          )}
        </span>
        <span>{pct}%</span>
      </div>
      <div
        role="progressbar"
        aria-label={tx("任务预算进度", "Task budget usage")}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={clamped}
        className="h-1.5 w-full overflow-hidden rounded-full bg-muted"
      >
        <div className={cn("h-full rounded-full transition-all", tone)} style={{ width: `${clamped}%` }} />
      </div>
    </div>
  );
}

export function TokenSpendAnalytics({
  fixedProjectId,
  fixedProjectName,
  onNavigate,
  fallbackTodaySpend,
  showCostGuard = false,
  defaultPeriod = "7d",
  onPeriodChange,
}: TokenSpendAnalyticsProps) {
  const { locale, tx } = useLocale();
  const [periodMode, setPeriodMode] = useState<PeriodMode>(defaultPeriod);
  const [draftSince, setDraftSince] = useState<string>(() => localDateIso(-6));
  const [draftUntil, setDraftUntil] = useState<string>(() => localDateIso(0));
  const [appliedCustom, setAppliedCustom] = useState<{ since: string; until: string } | null>(null);
  const [customError, setCustomError] = useState<string>("");

  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);
  const [searchInput, setSearchInput] = useState<string>("");
  const [debouncedSearch, setDebouncedSearch] = useState<string>("");
  const [sortBy, setSortBy] = useState<CostsAnalyticsSortBy>("cost");
  const [refreshTick, setRefreshTick] = useState(0);

  const [data, setData] = useState<CostsAnalyticsResponse | null>(null);
  const [tasks, setTasks] = useState<TaskSpendRow[]>([]);
  const [rollupCache, setRollupCache] = useState<{
    windowKey: string;
    projects: ProjectSpendRow[];
    unassigned: SpendMetrics;
    total: SpendMetrics;
  } | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [loadingMore, setLoadingMore] = useState<boolean>(false);
  const [error, setError] = useState<string>("");
  const requestSeq = useRef(0);

  useEffect(() => {
    setSelectedProjectId(null);
    setRollupCache(null);
  }, [fixedProjectId]);

  useEffect(() => {
    const trimmed = searchInput.trim();
    if (!trimmed) {
      setDebouncedSearch("");
      return;
    }
    const timer = window.setTimeout(() => setDebouncedSearch(trimmed), 200);
    return () => window.clearTimeout(timer);
  }, [searchInput]);

  const effectiveProjectId = fixedProjectId ?? selectedProjectId;

  const queryRange = useMemo((): Pick<CostsAnalyticsParams, "period" | "since" | "until"> | null => {
    if (periodMode === "custom") {
      if (!appliedCustom) return null;
      return {
        since: appliedCustom.since || null,
        until: appliedCustom.until || null,
      };
    }
    return { period: periodMode };
  }, [periodMode, appliedCustom]);

  const windowKey = useMemo(() => {
    if (!queryRange) return "";
    if (queryRange.period) return `period:${queryRange.period}`;
    return `custom:${queryRange.since ?? ""}:${queryRange.until ?? ""}`;
  }, [queryRange]);

  const loadAnalytics = useCallback(async (offset: number, append: boolean, signal?: AbortSignal) => {
    if (!queryRange) return;
    const seq = ++requestSeq.current;
    if (append) {
      setLoadingMore(true);
    } else {
      setLoading(true);
      setError("");
    }
    try {
      const response = await fetchCostsAnalytics(
        {
          ...queryRange,
          project_id: effectiveProjectId || undefined,
          search: debouncedSearch || undefined,
          sort_by: sortBy,
          limit: PAGE_LIMIT,
          offset,
        },
        signal,
      );
      if (signal?.aborted || seq !== requestSeq.current) return;
      setData(response);
      setTasks((prev) => (append ? [...prev, ...response.tasks] : response.tasks));
      if (!fixedProjectId && !selectedProjectId && !debouncedSearch) {
        setRollupCache({
          windowKey,
          projects: response.projects,
          unassigned: response.unassigned,
          total: response.total,
        });
      }
      setError("");
    } catch (err) {
      if (signal?.aborted || seq !== requestSeq.current) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (!signal?.aborted && seq === requestSeq.current) {
        setLoading(false);
        setLoadingMore(false);
      }
    }
  }, [queryRange, effectiveProjectId, debouncedSearch, sortBy, fixedProjectId, selectedProjectId, windowKey]);

  useEffect(() => {
    if (!queryRange) return;
    const ctrl = new AbortController();
    void loadAnalytics(0, false, ctrl.signal);
    return () => ctrl.abort();
  }, [loadAnalytics, queryRange, refreshTick]);

  const handleSelectPeriod = (next: PeriodMode) => {
    setCustomError("");
    setPeriodMode(next);
    onPeriodChange?.(next);
    if (next !== "custom") {
      setAppliedCustom(null);
    }
  };

  const handleApplyCustom = () => {
    const since = draftSince.trim();
    const until = draftUntil.trim();
    if (!since && !until) {
      setCustomError(tx("请至少选择开始日期或结束日期。", "Select a start or end date."));
      return;
    }
    if (since && until && until < since) {
      setCustomError(tx("结束日期不能早于开始日期。", "End date must be on or after start date."));
      return;
    }
    setCustomError("");
    setAppliedCustom({ since, until });
  };

  const handleTaskLinkClick = (event: ReactMouseEvent<HTMLAnchorElement>, taskId: string) => {
    if (!onNavigate || !isPlainClick(event)) return;
    event.preventDefault();
    onNavigate(workTaskSub(taskId));
  };

  if (fallbackTodaySpend && !data && (error || loading)) {
    return <FallbackTodaySpend spend={fallbackTodaySpend} showCostGuard={showCostGuard} />;
  }

  const rollupProjects =
    rollupCache && rollupCache.windowKey === windowKey
      ? rollupCache.projects
      : (data?.projects ?? []);
  const rollupUnassigned =
    rollupCache && rollupCache.windowKey === windowKey
      ? rollupCache.unassigned
      : (data?.unassigned ?? {
          runs: 0,
          running: 0,
          unpriced_runs: 0,
          cost_status: "known",
          provider_priced_usd: 0,
          equivalent_usd: 0,
          total_usd: 0,
          input_tokens: 0,
          output_tokens: 0,
          cache_read_tokens: 0,
          cache_creation_tokens: 0,
          total_tokens: 0,
          cache_reported_runs: 0,
          cache_hit_prompt_tokens: 0,
          cache_hit_read_tokens: 0,
        });
  const rollupTotal =
    rollupCache && rollupCache.windowKey === windowKey
      ? rollupCache.total
      : (data?.total ?? rollupUnassigned);

  const selectedProjectName =
    fixedProjectName
    ?? rollupProjects.find((p) => p.project_id === selectedProjectId)?.project_name
    ?? data?.project_name
    ?? selectedProjectId;

  return (
    <div className="space-y-4" data-token-spend-analytics="">
      {/* Time-range filter bar */}
      <div className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div
            role="group"
            aria-label={tx("时间段筛选", "Time range filter")}
            className="flex flex-wrap items-center gap-1 rounded-lg border border-border bg-muted/30 p-0.5"
          >
            {PERIOD_PRESETS.map((preset) => {
              const active = periodMode === preset.id;
              return (
                <button
                  key={preset.id}
                  type="button"
                  data-period-option={preset.id}
                  aria-pressed={active}
                  onClick={() => handleSelectPeriod(preset.id)}
                  className={cn(
                    "rounded-md px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11",
                    active
                      ? "bg-background text-foreground shadow-sm"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  {tx(preset.zh, preset.en)}
                </button>
              );
            })}
            <button
              type="button"
              data-period-option="custom"
              aria-pressed={periodMode === "custom"}
              onClick={() => handleSelectPeriod("custom")}
              className={cn(
                "rounded-md px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11",
                periodMode === "custom"
                  ? "bg-background text-foreground shadow-sm"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              {tx("自定义", "Custom")}
            </button>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={loading}
            onClick={() => setRefreshTick((n) => n + 1)}
            aria-label={tx("刷新统计", "Refresh analytics")}
            className="h-7 gap-1 px-2 text-xs text-muted-foreground hover:text-foreground"
          >
            <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} aria-hidden="true" />
            <span>{tx("刷新", "Refresh")}</span>
          </Button>
        </div>

        {periodMode === "custom" && (
          <div className="flex flex-wrap items-end gap-2 rounded-lg border border-border/80 bg-muted/20 p-2.5">
            <label className="flex flex-col gap-1 text-xs text-muted-foreground">
              <span>{tx("开始日期", "Start date")}</span>
              <input
                type="date"
                aria-label={tx("开始日期", "Start date")}
                data-custom-since=""
                value={draftSince}
                onChange={(event) => {
                  setDraftSince(event.target.value);
                  setCustomError("");
                }}
                className="h-8 rounded-md border border-input bg-background px-2 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-ring"
              />
            </label>
            <label className="flex flex-col gap-1 text-xs text-muted-foreground">
              <span>{tx("结束日期", "End date")}</span>
              <input
                type="date"
                aria-label={tx("结束日期", "End date")}
                data-custom-until=""
                value={draftUntil}
                onChange={(event) => {
                  setDraftUntil(event.target.value);
                  setCustomError("");
                }}
                className="h-8 rounded-md border border-input bg-background px-2 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-ring"
              />
            </label>
            <Button type="button" size="sm" onClick={handleApplyCustom} className="h-8 px-3 text-xs">
              {tx("应用", "Apply")}
            </Button>
            {customError && (
              <p role="alert" className="w-full text-xs text-destructive">
                {customError}
              </p>
            )}
          </div>
        )}
      </div>

      {/* Error alert (initial load with fallback returns <FallbackTodaySpend> above) */}
      {error && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
        >
          <span>{tx(`加载花费统计失败：${error}`, `Failed to load spend analytics: ${error}`)}</span>
          <Button type="button" variant="outline" size="sm" onClick={() => setRefreshTick((n) => n + 1)}>
            {tx("重试", "Retry")}
          </Button>
        </div>
      )}

      {/* Loading skeleton / spinner */}
      {loading && !data ? (
        <div className="flex items-center gap-2 py-4 text-xs text-muted-foreground" role="status">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
          <span>{tx("正在加载 Token 与预算花费统计…", "Loading token & budget spend analytics…")}</span>
        </div>
      ) : data ? (
        <>
          <KpiStrip total={data.total} />

          {showCostGuard && <CostGuardSummary />}

          {!fixedProjectId && (
            <ProjectRollupSection
              projects={rollupProjects}
              unassigned={rollupUnassigned}
              basisTotal={rollupTotal}
              selectedProjectId={selectedProjectId}
              onSelectProject={setSelectedProjectId}
              onNavigate={onNavigate}
            />
          )}

          {/* Task Granularity Section */}
          <div className="space-y-2.5" data-analytics-tasks="">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <h3 className="text-xs font-semibold text-foreground">{tx("按任务明细", "By task")}</h3>
                <span className="text-xs tabular-nums text-muted-foreground">
                  {tx(
                    `共 ${data.total_tasks} 个任务`,
                    `${data.total_tasks} ${data.total_tasks === 1 ? "task" : "tasks"}`,
                  )}
                </span>
                {!fixedProjectId && selectedProjectId && (
                  <span
                    data-active-project-filter={selectedProjectId}
                    className="inline-flex items-center gap-1 rounded-full border border-primary/40 bg-primary/10 px-2 py-0.5 text-[11px] font-medium text-primary"
                  >
                    <Folder className="h-3 w-3" aria-hidden="true" />
                    <span className="max-w-[10rem] truncate">{selectedProjectName}</span>
                    <button
                      type="button"
                      onClick={() => setSelectedProjectId(null)}
                      aria-label={tx("清除筛选", "Clear filter")}
                      className="ml-0.5 inline-flex items-center gap-0.5 rounded-full hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                    >
                      <X className="h-3 w-3" aria-hidden="true" />
                      <span>{tx("清除筛选", "Clear filter")}</span>
                    </button>
                  </span>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <div className="relative">
                  <Search
                    className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground"
                    aria-hidden="true"
                  />
                  <input
                    type="text"
                    value={searchInput}
                    onChange={(event) => setSearchInput(event.target.value)}
                    placeholder={tx("搜索任务名称 / ID", "Search task name / ID")}
                    aria-label={tx("搜索任务名称或 ID", "Search task name or ID")}
                    className="h-8 w-44 rounded-md border border-input bg-background pl-8 pr-7 text-xs text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-1 focus:ring-ring sm:w-52"
                  />
                  {searchInput && (
                    <button
                      type="button"
                      onClick={() => setSearchInput("")}
                      aria-label={tx("清除搜索", "Clear search")}
                      className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded p-0.5 text-muted-foreground hover:text-foreground"
                    >
                      <X className="h-3 w-3" aria-hidden="true" />
                    </button>
                  )}
                </div>

                <select
                  aria-label={tx("排序方式", "Sort by")}
                  value={sortBy}
                  onChange={(event) => setSortBy(event.target.value as CostsAnalyticsSortBy)}
                  className="h-8 rounded-md border border-input bg-background px-2 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-ring"
                >
                  {SORT_OPTIONS.map((opt) => (
                    <option key={opt.id} value={opt.id}>
                      {tx(opt.zh, opt.en)}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            {tasks.length === 0 ? (
              <p className="rounded-lg border border-border/70 bg-muted/20 px-3.5 py-4 text-xs text-muted-foreground">
                {debouncedSearch
                  ? tx("没有匹配当前搜索条件的任务。", "No tasks match the current search.")
                  : tx("该时间段内暂无任务花费记录。", "No task spend recorded in this period.")}
              </p>
            ) : (
              <ul className="divide-y divide-border/70 overflow-hidden rounded-lg border border-border bg-card">
                {tasks.map((task) => {
                  const hit = cacheHitRate(task.cache_hit_read_tokens, task.cache_hit_prompt_tokens);
                  return (
                    <li
                      key={task.task_id}
                      data-task-spend-row={task.task_id}
                      className="px-3.5 py-2.5 text-xs transition-colors hover:bg-accent/30"
                    >
                      <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
                        <div className="min-w-0 flex-1 space-y-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <a
                              href={`#work/${workTaskSub(task.task_id)}`}
                              onClick={(event) => handleTaskLinkClick(event, task.task_id)}
                              className="min-w-0 max-w-full truncate text-sm font-medium text-foreground underline-offset-2 hover:text-primary hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                              title={task.name || task.task_id}
                            >
                              {task.name || task.task_id}
                            </a>
                            <Badge variant={TASK_STATUS_VARIANT[task.status] ?? "outline"} className="shrink-0">
                              {taskStatusText(task.status, locale)}
                            </Badge>
                            {!fixedProjectId && task.project_name && (
                              <Badge variant="outline" className="max-w-[10rem] shrink-0 truncate font-normal">
                                {task.project_name}
                              </Badge>
                            )}
                          </div>
                          <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] tabular-nums text-muted-foreground">
                            <span>{tx(`${task.runs} 次运行`, `${task.runs} runs`)}</span>
                            {task.running > 0 && (
                              <span className="text-primary">
                                {tx(`${task.running} 运行中`, `${task.running} running`)}
                              </span>
                            )}
                            <span>
                              {tx(
                                `Token ${formatTokens(task.total_tokens)}（入 ${formatTokens(task.input_tokens)} · 读 ${formatTokens(task.cache_read_tokens)} · 出 ${formatTokens(task.output_tokens)}）`,
                                `Tokens ${formatTokens(task.total_tokens)} (In ${formatTokens(task.input_tokens)} · Read ${formatTokens(task.cache_read_tokens)} · Out ${formatTokens(task.output_tokens)})`,
                              )}
                            </span>
                            {hit && (
                              <span className="rounded bg-muted px-1.5 py-0 text-[10px] font-medium text-foreground/80">
                                {tx(`缓存命中 ${hit}`, `Cache ${hit}`)}
                              </span>
                            )}
                          </div>
                        </div>

                        <div className="shrink-0 sm:min-w-[12rem] sm:text-right">
                          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 tabular-nums sm:justify-end">
                            <span className="text-sm font-semibold text-foreground">
                              {formatUsd(task.provider_priced_usd)}
                            </span>
                            <span className="text-[11px] text-muted-foreground">{tx("按量", "billed")}</span>
                            {task.equivalent_usd > 0 && (
                              <>
                                <span className="text-sm font-medium text-foreground/85">
                                  {formatUsd(task.equivalent_usd)}
                                </span>
                                <span className="text-[11px] text-muted-foreground">{tx("订阅折算", "equiv")}</span>
                              </>
                            )}
                          </div>
                          <TaskBudgetMeter task={task} />
                        </div>
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}

            {data.more_tasks > 0 && (
              <div className="flex justify-center pt-1">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={loadingMore}
                  onClick={() => void loadAnalytics(tasks.length, true)}
                  className="text-xs"
                >
                  {loadingMore && <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
                  {tx(`加载更多（剩余 ${data.more_tasks}）`, `Load more (${data.more_tasks} remaining)`)}
                </Button>
              </div>
            )}
          </div>
        </>
      ) : null}
    </div>
  );
}
