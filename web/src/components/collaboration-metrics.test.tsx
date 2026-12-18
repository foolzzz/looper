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

  it("renders CollaborationMetricsSection with 4 KPI cards, mode comparison, and low-sample notice when n < 10", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(JSON.stringify({
        status: "ok",
        result: {
          days: 7,
          sample_size: 6,
          summary: {
            sample_size: 6,
            avg_active_wall_clock_ms: 120000,
            effective_concurrency_ratio: 2.35,
            coordination_tax_pct: 12,
            avg_room_messages: 8.5,
            peer_message_count: 42,
            peer_resolution_rate: 0.78,
            mention_to_action_p50_ms: 3400,
            circuit_break_count: 1,
            first_pass_rate: 0.83,
            review_rejection_count: 2,
            avg_human_interventions: 0.5,
            avg_cost_usd: 1.45,
            cache_hit_ratio: 0.86,
            wasted_work_pct: 4,
          },
          by_mode: {
            employee: {
              sample_size: 4,
              effective_concurrency_ratio: 2.6,
              coordination_tax_pct: 10,
              peer_resolution_rate: 0.85,
              cache_hit_ratio: 0.88,
              avg_cost_usd: 1.2,
            },
            planner: {
              sample_size: 2,
              effective_concurrency_ratio: 1.1,
              coordination_tax_pct: 42,
              peer_resolution_rate: 0.1,
              cache_hit_ratio: 0.52,
              avg_cost_usd: 2.1,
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
    expect(host.querySelector('[data-kpi-card="autonomy"]')?.textContent).toContain("78%");
    expect(host.querySelector('[data-kpi-card="quality"]')?.textContent).toContain("83%");
    expect(host.querySelector('[data-kpi-card="cost_efficiency"]')?.textContent).toContain("12%");
    expect(host.querySelector("[data-low-sample-notice]")?.textContent).toContain("n=6 < 10");
    const cmp = host.querySelector("[data-collaboration-mode-comparison]");
    expect(cmp).not.toBeNull();
    expect(cmp?.textContent).toContain("employee (n=4)");
    expect(cmp?.textContent).toContain("planner (n=2)");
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

  it("keeps TaskCollaborationScorecard collapsed by default while keeping alert badges always visible", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(JSON.stringify({
        status: "ok",
        result: {
          task_id: "task-score-1",
          effective_concurrency_ratio: 2.1,
          coordination_tax_pct: 14,
          peer_resolution_rate: 0.75,
          room_message_count: 9,
          peer_message_count: 6,
          mention_to_action_p50_ms: 4200,
          circuit_break_count: 2,
          ignored_mention_rate: 0.15,
          review_rejection_count: 1,
          total_fast_fix_rounds: 2,
          human_interventions: 1,
          first_pass_rate: 0.8,
          cache_hit_ratio: 0.84,
          wasted_work_pct: 6,
          total_cost_usd: 0.92,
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

    // Expand reveals 2x2 mobile responsive grid (`grid-cols-2 lg:grid-cols-4`)
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-scorecard-toggle]")!.click();
    });
    expect(card?.getAttribute("data-expanded")).toBe("true");
    const grid = host.querySelector("[data-scorecard-grid]");
    expect(grid).not.toBeNull();
    expect(grid?.className).toContain("grid-cols-2");
    expect(grid?.textContent).toContain("PRR 75%");
  });
});
