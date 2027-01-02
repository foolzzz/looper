// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CollaborationMetricsSection } from "@/components/collaboration-metrics-section";
import { TaskCollaborationScorecard } from "@/components/task-collaboration-scorecard";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

describe("4-Dimension Collaboration Metrics & Task Scorecard", () => {
  beforeEach(() => {
    applyLocale("zh");
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  });

  it("renders CollaborationMetricsSection from Wave 2 overall/by_mode schema with computed per-task averages and low-sample notice", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(JSON.stringify({
        status: "ok",
        result: {
          days: 7,
          project_id: null,
          window: { from: "2026-12-11T00:00:00Z", to: "2026-12-18T00:00:00Z" },
          sample_size: 6,
          low_sample: true,
          overall: {
            sample_size: 6,
            low_sample: true,
            room_message_count: 54, // total across 6 tasks -> avg 9.0/task (never shown as 54.0!)
            peer_message_count: 42,
            peer_thread_count: 14,
            peer_resolution_rate: 0.78,
            coordination_tax_pct: 12,
            effective_concurrency_ratio: 2.35,
            prompt_cache_hit_rate: 0.86,
            first_pass_rate: 0.83,
            total_fast_fix_rounds: 3,
            review_rejections: 2,
            circuit_break_count: 1,
            ignored_mention_count: 0,
            ignored_mention_rate: 0,
            human_interventions_total: 3,
            human_interventions_avg: 0.5,
            total_cost_usd: 9.0, // total across 6 tasks -> avg $1.50/task (never shown as $9.00!)
          },
          by_mode: {
            employee: {
              sample_size: 4,
              low_sample: true,
              effective_concurrency_ratio: 2.6,
              coordination_tax_pct: 10,
              peer_resolution_rate: 0.85,
              prompt_cache_hit_rate: 0.88,
              total_cost_usd: 4.8, // avg $1.20/task
            },
            planner: {
              sample_size: 2,
              low_sample: true,
              effective_concurrency_ratio: 1.1,
              coordination_tax_pct: 42,
              peer_resolution_rate: 0.1,
              prompt_cache_hit_rate: 0.52,
              total_cost_usd: 4.2, // avg $2.10/task
            },
          },
        },
      }), { status: 200 }),
    ));

    await act(async () => {
      root.render(<CollaborationMetricsSection />);
    });
    await settle();

    expect(host.querySelector('[data-kpi-card="delivery_speed"]')?.textContent).toContain("2.35×");
    const autonomyCard = host.querySelector('[data-kpi-card="autonomy"]')?.textContent ?? "";
    expect(autonomyCard).toContain("78%");
    expect(autonomyCard).toContain("9.0 条/任务");
    expect(autonomyCard).not.toContain("54.0");
    expect(host.querySelector('[data-kpi-card="quality"]')?.textContent).toContain("83%");
    expect(host.querySelector('[data-kpi-card="quality"]')?.textContent).toContain("0.5/任务");
    const costCard = host.querySelector('[data-kpi-card="cost_efficiency"]')?.textContent ?? "";
    expect(costCard).toContain("12%");
    expect(costCard).toContain("86%");
    expect(costCard).toContain("$1.50");
    expect(costCard).not.toContain("$9.00");

    expect(host.querySelector("[data-low-sample-notice]")?.textContent).toContain("n=6 < 10");
    const cmp = host.querySelector("[data-collaboration-mode-comparison]");
    expect(cmp).not.toBeNull();
    expect(cmp?.textContent).toContain("employee (n=4)");
    expect(cmp?.textContent).toContain("planner (n=2)");
    expect(cmp?.textContent).toContain("$1.20");
    expect(cmp?.textContent).toContain("$2.10");
  });

  it("degrades gracefully with clean empty state when collaboration_overview returns 404", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(JSON.stringify({
        status: "error",
        error: { code: "not_found", message: "no POST /api/v1/metrics/collaboration_overview" },
      }), { status: 404 }),
    ));

    await act(async () => {
      root.render(<CollaborationMetricsSection />);
    });
    await settle();

    expect(host.querySelector("[data-collaboration-empty]")).not.toBeNull();
    expect(consoleError).not.toHaveBeenCalled();
  });

  it("unwraps Wave 2 nested 4-dim task_collaboration payload, stays collapsed with always-visible alerts, and expands to 2x2 grid", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(JSON.stringify({
        status: "ok",
        result: {
          task_id: "task-score-1",
          project_id: "proj-1",
          coordinator_mode: "employee",
          status: "completed",
          delivery_speed: {
            end_to_end_wall_clock_ms: 180000,
            active_wall_clock_ms: 95000,
            first_worker_queue_ms: 2500,
            worker_active_ms: 200000,
            coordinator_active_ms: 15000,
            cold_start_ms: 3000,
            effective_concurrency_ratio: 2.1,
          },
          collaboration_autonomy: {
            room_message_count: 9,
            peer_message_count: 6,
            peer_thread_count: 4,
            peer_resolved_threads: 3,
            peer_resolution_rate: 0.75,
            mention_to_action_p50_ms: 4200,
            mention_to_action_p95_ms: 8100,
            avg_thread_rounds: 2.0,
            circuit_break_count: 2,
            ignored_mention_count: 1,
            ignored_mention_rate: 0.15,
            human_interventions: 1,
          },
          quality: {
            total_seats: 3,
            work_seats: 2,
            succeeded_seats: 2,
            failed_seats: 0,
            first_pass_seats: 1,
            first_pass_rate: 0.8,
            total_fast_fix_rounds: 2,
            review_rejections: 1,
            has_alerts: true,
          },
          cost_efficiency: {
            coordination_tax_pct: 14,
            total_cost_usd: 0.92,
            wasted_cost_usd: 0.05,
            wasted_active_ms: 6000,
            wasted_work_pct: 6,
            total_input_tokens: 50000,
            output_tokens: 8000,
            cache_read_tokens: 42000,
            cache_creation_tokens: 2000,
            prompt_cache_hit_rate: 0.84,
          },
        },
      }), { status: 200 }),
    ));

    await act(async () => {
      root.render(<TaskCollaborationScorecard taskId="task-score-1" />);
    });
    await settle();

    const card = host.querySelector("[data-task-collaboration-scorecard]");
    expect(card?.getAttribute("data-expanded")).toBe("false");
    expect(host.querySelector("[data-scorecard-grid]")).toBeNull();

    // All three alert badges must remain visible even while collapsed!
    expect(host.querySelector('[data-scorecard-alert="circuit_break"]')?.textContent).toContain("熔断 2 次");
    expect(host.querySelector('[data-scorecard-alert="ignored_mention"]')?.textContent).toContain("15%");
    expect(host.querySelector('[data-scorecard-alert="review_rejections"]')?.textContent).toContain("评审退回 1 次");

    // Expand reveals 2x2 mobile responsive grid (`grid-cols-2 lg:grid-cols-4`) with nested Wave 2 fields
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-scorecard-toggle]")!.click();
    });
    expect(card?.getAttribute("data-expanded")).toBe("true");
    const grid = host.querySelector("[data-scorecard-grid]");
    expect(grid).not.toBeNull();
    expect(grid?.className).toContain("grid-cols-2");
    expect(grid?.textContent).toContain("2.10×");
    expect(grid?.textContent).toContain("首派排队 3s");
    expect(grid?.textContent).toContain("PRR 75%");
    expect(grid?.textContent).toContain("缓存 84%");
    expect(grid?.textContent).toContain("$0.92");
  });

  it("formats percentage-point coordination tax without multiplying values <= 1 by 100", async () => {
    await act(async () => {
      root.render(
        <TaskCollaborationScorecard
          taskId="task-tax-1"
          initialMetrics={{
            task_id: "task-tax-1",
            effective_concurrency_ratio: 1.5,
            coordination_tax_pct: 1.0,
            wasted_work_pct: 0.5,
            peer_resolution_rate: 0.75,
            first_pass_rate: 0.9,
            cache_hit_ratio: 0.5,
          }}
        />,
      );
    });

    // 1.0 percentage points must render as 1% (never 100%), while ratio 0.75 renders as 75%
    expect(host.textContent).toContain("1%");
    expect(host.textContent).not.toContain("100%");
    expect(host.textContent).toContain("75%");

    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-scorecard-toggle]")!.click();
    });
    expect(host.textContent).toContain("0.5%");
    expect(host.textContent).toContain("50%");
  });
});
