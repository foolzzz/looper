// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TokenSpendAnalytics } from "@/components/token-spend-analytics";
import {
  budgetRatio,
  cacheHitRate,
  fetchCostsAnalytics,
  formatTokens,
  type CostsAnalyticsResponse,
} from "@/lib/api-costs-analytics";
import { applyLocale, LOCALE_STORAGE_KEY } from "@/lib/i18n";

vi.mock("@/lib/api-costs-analytics", async (original) => ({
  ...await original<typeof import("@/lib/api-costs-analytics")>(),
  fetchCostsAnalytics: vi.fn(),
}));
vi.mock("@/components/cost-guard-summary", () => ({
  CostGuardSummary: () => <div data-mock-cost-guard="">CostGuardSummary</div>,
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function sampleResponse(overrides: Partial<CostsAnalyticsResponse> = {}): CostsAnalyticsResponse {
  return {
    since: "2026-12-10T00:00:00+00:00",
    until: null,
    project_id: null,
    project_name: null,
    total: {
      runs: 120,
      running: 2,
      unpriced_runs: 1,
      cost_status: "unknown",
      provider_priced_usd: 1.25,
      equivalent_usd: 18.4,
      total_usd: 19.65,
      input_tokens: 420_000,
      output_tokens: 95_000,
      cache_read_tokens: 3_100_000,
      cache_creation_tokens: 180_000,
      total_tokens: 3_795_000,
      cache_reported_runs: 118,
      cache_hit_prompt_tokens: 3_680_000,
      cache_hit_read_tokens: 3_100_000,
    },
    unassigned: {
      runs: 10,
      running: 0,
      unpriced_runs: 0,
      cost_status: "known",
      provider_priced_usd: 0.25,
      equivalent_usd: 1.4,
      total_usd: 1.65,
      input_tokens: 20_000,
      output_tokens: 5_000,
      cache_read_tokens: 100_000,
      cache_creation_tokens: 10_000,
      total_tokens: 135_000,
      cache_reported_runs: 10,
      cache_hit_prompt_tokens: 130_000,
      cache_hit_read_tokens: 100_000,
    },
    projects: [
      {
        project_id: "proj-mr",
        project_name: "mr-review",
        project_task_budget_usd: 5.0,
        tasks_count: 6,
        runs: 80,
        running: 2,
        unpriced_runs: 1,
        cost_status: "unknown",
        provider_priced_usd: 0.8,
        equivalent_usd: 12.0,
        total_usd: 12.8,
        input_tokens: 300_000,
        output_tokens: 60_000,
        cache_read_tokens: 2_200_000,
        cache_creation_tokens: 120_000,
        total_tokens: 2_680_000,
        cache_reported_runs: 78,
        cache_hit_prompt_tokens: 2_620_000,
        cache_hit_read_tokens: 2_200_000,
      },
      {
        project_id: "proj-ops",
        project_name: "ops-triage",
        project_task_budget_usd: null,
        tasks_count: 3,
        runs: 30,
        running: 0,
        unpriced_runs: 0,
        cost_status: "known",
        provider_priced_usd: 0.2,
        equivalent_usd: 5.0,
        total_usd: 5.2,
        input_tokens: 100_000,
        output_tokens: 30_000,
        cache_read_tokens: 800_000,
        cache_creation_tokens: 50_000,
        total_tokens: 980_000,
        cache_reported_runs: 30,
        cache_hit_prompt_tokens: 950_000,
        cache_hit_read_tokens: 800_000,
      },
    ],
    tasks: [
      {
        task_id: "task-mr-26",
        name: "MR !26 review",
        status: "executing",
        project_id: "proj-mr",
        project_name: "mr-review",
        last_run_at: "2026-12-17T06:28:00+00:00",
        task_budget_usd: 5.0,
        own_budget_usd: null,
        all_time_spent_usd: 2.15,
        runs: 12,
        running: 1,
        unpriced_runs: 0,
        cost_status: "known",
        provider_priced_usd: 0.5,
        equivalent_usd: 1.65,
        total_usd: 2.15,
        input_tokens: 48_200,
        output_tokens: 12_000,
        cache_read_tokens: 540_000,
        cache_creation_tokens: 20_000,
        total_tokens: 620_200,
        cache_reported_runs: 12,
        cache_hit_prompt_tokens: 608_200,
        cache_hit_read_tokens: 540_000,
      },
      {
        task_id: "task-ops-9",
        name: "Nightly alarm digest",
        status: "completed",
        project_id: "proj-ops",
        project_name: "ops-triage",
        last_run_at: "2026-12-16T22:00:00+00:00",
        task_budget_usd: 2.0,
        own_budget_usd: 2.0,
        all_time_spent_usd: 2.1,
        runs: 5,
        running: 0,
        unpriced_runs: 0,
        cost_status: "known",
        provider_priced_usd: 0.2,
        equivalent_usd: 1.9,
        total_usd: 2.1,
        input_tokens: 20_000,
        output_tokens: 4_000,
        cache_read_tokens: 160_000,
        cache_creation_tokens: 10_000,
        total_tokens: 194_000,
        cache_reported_runs: 5,
        cache_hit_prompt_tokens: 190_000,
        cache_hit_read_tokens: 160_000,
      },
    ],
    total_tasks: 2,
    more_tasks: 0,
    ...overrides,
  };
}

function setInputValue(input: HTMLInputElement, value: string) {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

describe("api-costs-analytics helpers", () => {
  it("formats token counts, cache hit rates, and budget ratios", () => {
    expect(formatTokens(0)).toBe("0");
    expect(formatTokens(850)).toBe("850");
    expect(formatTokens(48_200)).toBe("48.2K");
    expect(formatTokens(1_240_000)).toBe("1.24M");
    expect(cacheHitRate(3_100_000, 3_680_000)).toBe("84%");
    expect(cacheHitRate(0, 0)).toBeNull();
    expect(budgetRatio(2.15, 5.0)).toBeCloseTo(0.43, 5);
    expect(budgetRatio(2.15, null)).toBeNull();
  });
});

describe("TokenSpendAnalytics", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    vi.resetAllMocks();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    vi.restoreAllMocks();
  });

  it("switches time periods (today, 7d, custom) and validates custom date range", async () => {
    vi.mocked(fetchCostsAnalytics).mockResolvedValue(sampleResponse());

    await act(async () => {
      root.render(<TokenSpendAnalytics defaultPeriod="today" />);
    });

    expect(fetchCostsAnalytics).toHaveBeenCalledWith(
      expect.objectContaining({ period: "today", sort_by: "cost", limit: 50, offset: 0 }),
      expect.any(AbortSignal),
    );
    expect(host.textContent).toContain("3.79M");
    expect(host.textContent).toContain("$1.25");
    expect(host.textContent).toContain("$18.40");
    expect(host.textContent).toContain("前台管家 / 未归属项目");

    const btn7d = host.querySelector<HTMLButtonElement>('[data-period-option="7d"]')!;
    await act(async () => btn7d.click());
    expect(fetchCostsAnalytics).toHaveBeenLastCalledWith(
      expect.objectContaining({ period: "7d" }),
      expect.any(AbortSignal),
    );

    const btnCustom = host.querySelector<HTMLButtonElement>('[data-period-option="custom"]')!;
    await act(async () => btnCustom.click());
    const sinceInput = host.querySelector<HTMLInputElement>("[data-custom-since]")!;
    const untilInput = host.querySelector<HTMLInputElement>("[data-custom-until]")!;
    const applyBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "应用")!;

    await act(async () => {
      setInputValue(sinceInput, "2026-12-15");
      setInputValue(untilInput, "2026-12-10");
    });
    const callsBeforeInvalid = vi.mocked(fetchCostsAnalytics).mock.calls.length;
    await act(async () => applyBtn.click());
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("结束日期不能早于开始日期");
    expect(vi.mocked(fetchCostsAnalytics).mock.calls.length).toBe(callsBeforeInvalid);

    await act(async () => {
      setInputValue(sinceInput, "2026-12-01");
      setInputValue(untilInput, "2026-12-17");
    });
    await act(async () => applyBtn.click());
    expect(fetchCostsAnalytics).toHaveBeenLastCalledWith(
      expect.objectContaining({ since: "2026-12-01", until: "2026-12-17" }),
      expect.any(AbortSignal),
    );
    const lastParams = vi.mocked(fetchCostsAnalytics).mock.calls.at(-1)?.[0];
    expect(lastParams?.period).toBeUndefined();
  });

  it("drills down from project rollup into filtered tasks and renders task budget progress bars", async () => {
    const onNavigate = vi.fn();
    vi.mocked(fetchCostsAnalytics).mockImplementation(async (params) => {
      const full = sampleResponse();
      if (params?.project_id === "proj-mr") {
        return {
          ...full,
          project_id: "proj-mr",
          project_name: "mr-review",
          projects: [full.projects[0]],
          tasks: [full.tasks[0]],
          total_tasks: 1,
        };
      }
      return full;
    });

    await act(async () => {
      root.render(<TokenSpendAnalytics defaultPeriod="7d" onNavigate={onNavigate} />);
    });

    // Both tasks initially visible with budget progress bars
    const meterOk = host.querySelector('[data-task-budget-meter="task-mr-26"]')!;
    expect(meterOk.textContent).toContain("已花 $2.15 / 上限 $5.00");
    expect(meterOk.textContent).toContain("43%");
    expect(meterOk.querySelector('[role="progressbar"]')?.getAttribute("aria-valuenow")).toBe("43");

    const meterOver = host.querySelector('[data-task-budget-meter="task-ops-9"]')!;
    expect(meterOver.textContent).toContain("105%");
    expect(meterOver.querySelector('[role="progressbar"]')?.getAttribute("aria-valuenow")).toBe("100");

    // Click project row button to drill down
    const projButton = host.querySelector<HTMLButtonElement>('[data-project-row="proj-mr"] button')!;
    await act(async () => projButton.click());

    expect(fetchCostsAnalytics).toHaveBeenLastCalledWith(
      expect.objectContaining({ project_id: "proj-mr" }),
      expect.any(AbortSignal),
    );
    expect(host.querySelector('[data-active-project-filter="proj-mr"]')?.textContent).toContain("mr-review");
    expect(host.querySelectorAll("[data-task-spend-row]")).toHaveLength(1);
    // Project rollup keeps both projects visible for easy switching
    expect(host.querySelectorAll("[data-project-row]")).toHaveLength(2);

    // Clicking task link invokes onNavigate with work task sub
    const taskLink = host.querySelector<HTMLAnchorElement>('[data-task-spend-row="task-mr-26"] a')!;
    await act(async () => taskLink.click());
    expect(onNavigate).toHaveBeenCalledWith("task/task-mr-26");

    // Clear filter restores all tasks
    const clearBtn = host.querySelector<HTMLButtonElement>('[data-active-project-filter="proj-mr"] button')!;
    await act(async () => clearBtn.click());
    expect(host.querySelector("[data-active-project-filter]")).toBeNull();
    expect(host.querySelectorAll("[data-task-spend-row]")).toHaveLength(2);
  });

  it("renders full bilingual zh and en labels without Chinese leaks in English mode", async () => {
    vi.mocked(fetchCostsAnalytics).mockResolvedValue(sampleResponse());

    await act(async () => {
      root.render(<TokenSpendAnalytics defaultPeriod="7d" showCostGuard />);
    });
    expect(host.textContent).toContain("总 Token");
    expect(host.textContent).toContain("按量计费");
    expect(host.textContent).toContain("订阅折算");
    expect(host.textContent).toContain("按项目汇总");
    expect(host.textContent).toContain("按任务明细");

    await act(async () => {
      applyLocale("en");
    });
    const enText = host.textContent ?? "";
    expect(enText).toContain("Total tokens");
    expect(enText).toContain("Provider-priced");
    expect(enText).toContain("Subscription equivalent");
    expect(enText).toContain("By project");
    expect(enText).toContain("By task");
    expect(enText).toContain("Manager / Unassigned");
    expect(enText).not.toMatch(/[\u4e00-\u9fff]/);
  });

  it("gracefully falls back to today spend summary without error alert when analytics fails", async () => {
    vi.mocked(fetchCostsAnalytics).mockRejectedValue(new Error("endpoint unavailable"));

    await act(async () => {
      root.render(
        <TokenSpendAnalytics
          defaultPeriod="today"
          showCostGuard
          fallbackTodaySpend={{
            since: "2026-12-17T00:00:00Z",
            provider_priced_usd: 1.5,
            equivalent_usd: 2.25,
            runs: 5,
            running: 0,
            unpriced_runs: 1,
          }}
        />,
      );
    });

    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.textContent).toContain("$1.50");
    expect(host.textContent).toContain("按量计费");
    expect(host.textContent).toContain("$2.25");
    expect(host.textContent).toContain("订阅折算");
    expect(host.textContent).toContain("未计价运行：1 次");
    expect(host.querySelector("[data-mock-cost-guard]")).not.toBeNull();
  });

  it("shows retryable error alert when switching period fails after initial load and calls onPeriodChange", async () => {
    const onPeriodChange = vi.fn();
    vi.mocked(fetchCostsAnalytics)
      .mockResolvedValueOnce(sampleResponse())
      .mockRejectedValueOnce(new Error("timeout"));

    await act(async () => {
      root.render(
        <TokenSpendAnalytics
          defaultPeriod="today"
          onPeriodChange={onPeriodChange}
          fallbackTodaySpend={{
            since: "2026-12-17T00:00:00Z",
            provider_priced_usd: 1.5,
            equivalent_usd: 2.25,
            runs: 5,
            running: 0,
            unpriced_runs: 0,
          }}
        />,
      );
    });
    expect(host.querySelector('[role="alert"]')).toBeNull();

    const btn30d = host.querySelector<HTMLButtonElement>('[data-period-option="30d"]')!;
    await act(async () => btn30d.click());

    expect(onPeriodChange).toHaveBeenCalledWith("30d");
    const alert = host.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain("timeout");
  });
});
