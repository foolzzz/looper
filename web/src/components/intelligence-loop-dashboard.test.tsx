// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { IntelligenceLoopDashboard } from "./intelligence-loop-dashboard";
import type { IntelligenceLoopMetrics } from "@/lib/api-intelligence-loop";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => vi.unstubAllGlobals());

const SAMPLE_METRICS: IntelligenceLoopMetrics = {
  days: 7,
  filters: { project_id: null, bot_id: null },
  window: {
    start: "2026-12-20T00:00:00Z",
    end: "2026-12-27T00:00:00Z",
    days: 7,
    comparison_start: "2026-11-22T00:00:00Z",
    comparison_end: "2026-12-20T00:00:00Z",
  },
  task_quality: {
    first_pass_rate: { n: 25, k: 21, value: 0.84, wilson: [0.65, 0.94] },
    mean_attempts_per_accepted: { n: 25, mean: 1.24, buckets: { "1": 21, "2": 3, "3": 1, "4+": 0 } },
    cost_per_completed_task: {
      provider_priced: { mean_usd: 0.42, n_known: 20, unknown: 1, cost_status: "unknown" },
      equivalent: { mean_usd: null, n_known: 0, unknown: 0, cost_status: "known" },
    },
    unpriced_runs: {
      total: 3,
      rate: 0.05,
      by_cause: {
        missing_catalog_price: 1,
        subscription_oauth: 1,
        aborted_no_result: 1,
        model_alias_mismatch: 0,
      },
      top_offenders: [],
    },
  },
  bot_memory: {
    hit_rate: {
      eligible_turns: 40,
      injected_turns: 32,
      ratio: 0.8,
      by_tier: { tier1_soul: 32, tier2_hot_memory: 32, tier3_topic: 10, tier4_archive: 2 },
      avg_injected_chars: 1200,
      budget_utilization_ratio: 0.3,
    },
    guardrails: {
      total_events: 10,
      by_guardrail: {
        secret_detected: 2,
        provenance_stamped: 6,
        protected_line_restored: 1,
        bulk_delete_restored: 1,
        path_stale_flagged: 0,
        resurrection_blocked: 0,
        concurrent_conflict: 0,
        burst_barrier_blocked: 0,
      },
      false_positive_overrides: 1,
      false_positive_rate: 0.1,
    },
    tidy_up: {
      runs_total: 4,
      runs_applied: 2,
      runs_skipped: 2,
      actions_total: { merge: 2, retire: 1, demote: 1, journal_migrate: 0, operator_chat_add: 0 },
      batches_applied: 2,
      batches_undone: 0,
      undo_rate: 0,
    },
  },
  smart_routing_health: {
    routed_turns: 12,
    fast_share: 0.5,
    active_open_circuits: 0,
    circuit_breaks_in_window: 0,
    estimated_savings_usd: 0.18,
  },
  eval_flywheel: {
    captured_cases_total: 5,
    exported_repo_cases_total: 2,
    last_smoke_pass_rate: 1.0,
    pending_circuit_break_leads: 0,
    candidates: [
      {
        source_kind: "task_rework",
        task_id: "task-rework-1",
        circuit_break_id: null,
        project_id: "proj-1",
        status: "failed",
        title: "Fix flaky migration test",
        max_attempt: 3,
        failed_attempts: 2,
        failure_kinds: ["check_failed"],
        updated_at: "2026-12-27T01:00:00Z",
      },
    ],
  },
};

describe("IntelligenceLoopDashboard", () => {
  it("does not fetch on initial mount (lazy-loaded to protect browser stand-in guard)", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    await act(async () => root.render(<IntelligenceLoopDashboard />));
    expect(fetchMock).not.toHaveBeenCalled();
    act(() => root.unmount());
    container.remove();
  });

  it("loads metrics on expand, diagnoses unpriced runs, and exports a candidate eval case", async () => {
    const calledPaths: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        calledPaths.push(String(input));
        if (String(input).endsWith("/api/v1/metrics/intelligence_loop")) {
          return Response.json({ status: "ok", result: SAMPLE_METRICS });
        }
        if (String(input).endsWith("/api/v1/metrics/unpriced_runs_diagnose")) {
          return Response.json({
            status: "ok",
            result: {
              days: 7,
              window: { start: "2026-12-20T00:00:00Z", end: "2026-12-27T00:00:00Z" },
              total_ended_runs: 60,
              unpriced_total: 3,
              unpriced_rate: 0.05,
              by_cause: {
                missing_catalog_price: 1,
                subscription_oauth: 1,
                aborted_no_result: 1,
                model_alias_mismatch: 0,
              },
              top_offenders: [],
              causes: [
                {
                  cause: "missing_catalog_price",
                  count: 1,
                  total_tokens: 1500,
                  remediation: "Add all four prices in Settings -> Providers.",
                  target_hash: "#settings/providers",
                  top_groups: [],
                  recent_records: [],
                },
              ],
            },
          });
        }
        if (String(input).endsWith("/api/v1/eval_flywheel/export_task_case")) {
          return Response.json({
            status: "ok",
            result: {
              case: {
                case_id: "case-abc123",
                title: "Task rework regression",
                source_kind: "task_rework",
                source_ref: "task-rework-1",
              },
              export: {
                export_id: "efe_111122223333",
                case_id: "case-abc123",
                export_path: ".local/eval_flywheel/case-abc123.json",
                redaction_sha256: "a".repeat(64),
                ci_gate_status: "pending",
              },
            },
          });
        }
        return Response.json({ status: "error", error: { code: "not_found", message: "unexpected" } }, { status: 404 });
      }),
    );

    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    await act(async () => root.render(<IntelligenceLoopDashboard />));

    const toggleBtn = container.querySelector("button[aria-expanded='false']") as HTMLButtonElement;
    expect(toggleBtn).toBeTruthy();
    await act(async () => {
      toggleBtn.click();
    });

    expect(calledPaths.some((p) => p.endsWith("/api/v1/metrics/intelligence_loop"))).toBe(true);
    expect(container.textContent).toContain("84%");

    const buttons = Array.from(container.querySelectorAll("button"));
    const diagBtn = buttons.find((b) => /Diagnose 4 root causes|展开四类根因诊断/i.test(b.textContent || ""));
    expect(diagBtn).toBeTruthy();
    await act(async () => {
      diagBtn!.click();
    });
    expect(calledPaths.some((p) => p.endsWith("/api/v1/metrics/unpriced_runs_diagnose"))).toBe(true);
    expect(container.textContent).toContain("missing_catalog_price");

    const exportBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      /Export Eval Case|脱敏转 Eval 用例/i.test(b.textContent || ""),
    );
    expect(exportBtn).toBeTruthy();
    await act(async () => {
      exportBtn!.click();
    });
    expect(calledPaths.some((p) => p.endsWith("/api/v1/eval_flywheel/export_task_case"))).toBe(true);
    expect(container.textContent).toContain("case-abc123");

    act(() => root.unmount());
    container.remove();
  });

  it("ignores stale metrics responses when switching time windows rapidly", async () => {
    let callIdx = 0;
    let resolveSlow30: ((res: Response) => void) | undefined;
    let resolveFast14: ((res: Response) => void) | undefined;

    vi.stubGlobal(
      "fetch",
      vi.fn((input: string) => {
        if (String(input).endsWith("/api/v1/metrics/intelligence_loop")) {
          callIdx += 1;
          if (callIdx === 1) {
            return Promise.resolve(
              Response.json({
                status: "ok",
                result: { ...SAMPLE_METRICS, days: 7 },
              }),
            );
          }
          if (callIdx === 2) {
            return new Promise<Response>((resolve) => {
              resolveSlow30 = resolve;
            });
          }
          return new Promise<Response>((resolve) => {
            resolveFast14 = resolve;
          });
        }
        return Promise.resolve(Response.json({ status: "ok", result: {} }));
      }),
    );

    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    await act(async () => root.render(<IntelligenceLoopDashboard />));

    const toggleBtn = container.querySelector("button[aria-expanded='false']") as HTMLButtonElement;
    await act(async () => {
      toggleBtn.click();
    });
    expect(container.textContent).toContain("84%");

    // Click 30d (slow), then immediately click 14d (faster)
    const btn30 = Array.from(container.querySelectorAll("button")).find((b) => b.textContent?.trim() === "30d")!;
    const btn14 = Array.from(container.querySelectorAll("button")).find((b) => b.textContent?.trim() === "14d")!;

    await act(async () => {
      btn30.click();
    });
    await act(async () => {
      btn14.click();
    });

    // Resolve 14d first with 91%, then stale 30d with 12%
    await act(async () => {
      resolveFast14?.(
        Response.json({
          status: "ok",
          result: {
            ...SAMPLE_METRICS,
            days: 14,
            task_quality: {
              ...SAMPLE_METRICS.task_quality,
              first_pass_rate: { ...SAMPLE_METRICS.task_quality.first_pass_rate, value: 0.91 },
            },
          },
        }),
      );
    });
    expect(container.textContent).toContain("91%");

    await act(async () => {
      resolveSlow30?.(
        Response.json({
          status: "ok",
          result: {
            ...SAMPLE_METRICS,
            days: 30,
            task_quality: {
              ...SAMPLE_METRICS.task_quality,
              first_pass_rate: { ...SAMPLE_METRICS.task_quality.first_pass_rate, value: 0.12 },
            },
          },
        }),
      );
    });
    // Must stay on 91% and NOT revert to stale 30d's 12%
    expect(container.textContent).toContain("91%");
    expect(container.textContent).not.toContain("12%");

    act(() => root.unmount());
    container.remove();
  });
});
