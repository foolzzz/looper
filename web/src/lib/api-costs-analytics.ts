import { callV1 } from "@/lib/v1";

export type CostsAnalyticsPeriod = "today" | "24h" | "7d" | "30d" | "this_month" | "all";
export type CostsAnalyticsSortBy = "cost" | "tokens" | "runs" | "recent";
export type CostStatus = "known" | "estimated" | "subscription_unpriced" | "unknown";

export interface SpendMetrics {
  runs: number;
  running: number;
  unpriced_runs: number;
  cost_status: CostStatus | string;
  provider_priced_usd: number;
  equivalent_usd: number;
  total_usd: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  total_tokens: number;
  cache_reported_runs: number;
  cache_hit_prompt_tokens: number;
  cache_hit_read_tokens: number;
}

export interface ProjectSpendRow extends SpendMetrics {
  project_id: string;
  project_name: string | null;
  project_task_budget_usd: number | null;
  tasks_count: number;
}

export interface TaskSpendRow extends SpendMetrics {
  task_id: string;
  name: string;
  status: string;
  project_id: string | null;
  project_name: string | null;
  last_run_at: string | null;
  task_budget_usd: number | null;
  own_budget_usd: number | null;
  all_time_spent_usd: number;
}

export interface CostsAnalyticsResponse {
  since: string | null;
  until: string | null;
  project_id: string | null;
  project_name: string | null;
  total: SpendMetrics;
  unassigned: SpendMetrics;
  projects: ProjectSpendRow[];
  tasks: TaskSpendRow[];
  total_tasks: number;
  more_tasks: number;
}

export interface CostsAnalyticsParams {
  period?: CostsAnalyticsPeriod;
  since?: string | null;
  until?: string | null;
  project_id?: string | null;
  project?: string | null;
  search?: string | null;
  sort_by?: CostsAnalyticsSortBy;
  limit?: number;
  offset?: number;
}

export async function fetchCostsAnalytics(
  params: CostsAnalyticsParams = {},
  signal?: AbortSignal,
): Promise<CostsAnalyticsResponse> {
  const body: Record<string, unknown> = {};
  const hasExplicitRange = Boolean(params.since || params.until);
  if (hasExplicitRange) {
    if (params.since) body.since = params.since;
    if (params.until) body.until = params.until;
  } else if (params.period) {
    body.period = params.period;
  }
  if (params.project_id) body.project_id = params.project_id;
  else if (params.project) body.project = params.project;
  if (params.search && params.search.trim()) body.search = params.search.trim();
  if (params.sort_by) body.sort_by = params.sort_by;
  if (typeof params.limit === "number") body.limit = params.limit;
  if (typeof params.offset === "number") body.offset = params.offset;

  const response = await callV1<CostsAnalyticsResponse>("/api/v1/costs/analytics", body, { signal });
  if ("status" in response) {
    throw new Error("Unexpected confirmation response from costs analytics.");
  }
  return response;
}

/** Formats token counts cleanly: 850, 48.2K, 1.24M, 2.5B. */
export function formatTokens(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return "0";
  if (n < 1_000) return String(Math.round(n));
  const trim = (value: string) => value.replace(/\.?0+$/, "");
  if (n < 1_000_000) {
    return `${trim((n / 1_000).toFixed(n < 10_000 ? 2 : 1))}K`;
  }
  if (n < 1_000_000_000) {
    return `${trim((n / 1_000_000).toFixed(2))}M`;
  }
  return `${trim((n / 1_000_000_000).toFixed(2))}B`;
}

/** Cache hit rate percentage string (e.g. "84%"), or null when prompt tokens are unavailable. */
export function cacheHitRate(read: number, prompt: number): string | null {
  if (!Number.isFinite(prompt) || prompt <= 0 || !Number.isFinite(read) || read < 0) return null;
  const ratio = Math.min(1, Math.max(0, read / prompt));
  return `${Math.round(ratio * 100)}%`;
}

/** Ratio of spent USD to budget cap USD (unclamped >= 0), or null when no positive cap is configured. */
export function budgetRatio(spent: number, cap: number | null): number | null {
  if (cap == null || !Number.isFinite(cap) || cap <= 0 || !Number.isFinite(spent)) return null;
  return Math.max(0, spent / cap);
}
