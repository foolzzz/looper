import { describe, expect, it, vi } from "vitest";
import {
  createIntelligenceHealthCache,
  fetchIntelligenceHealthSummary,
  type IntelligenceHttpRequestFn,
} from "./intelligence-health";
import type { DesktopDoctorReport } from "./desktop-service-manager";

const AUTH = {
  baseUrl: "http://127.0.0.1:8767",
  bearerToken: "looper_dev_test",
};

function okResponse(result: Record<string, unknown>) {
  return {
    statusCode: 200,
    headers: {},
    body: JSON.stringify({ status: "ok", result }),
  };
}

describe("intelligence-health", () => {
  it("combines intelligence_loop metrics with local Mode C doctor report", async () => {
    const requestFn = vi.fn<IntelligenceHttpRequestFn>(async (opts) => {
      if (opts.url.endsWith("/api/v1/metrics/intelligence_loop")) {
        return okResponse({
          days: 7,
          task_quality: {
            first_pass_rate: { insufficient: false, n: 12, rate: 0.8333 },
            unpriced_runs: { total: 2, rate: 0.05, by_cause: {} },
          },
          bot_memory: {
            hit_rate: { eligible_turns: 20, injected_turns: 15, ratio: 0.75 },
          },
          smart_routing_health: {
            active_open_circuits: 1,
          },
        });
      }
      throw new Error(`unexpected url: ${opts.url}`);
    });

    const localDoctorFn = vi.fn(async (): Promise<DesktopDoctorReport> => ({
      ok: false,
      checks: [
        { id: "launchagent", status: "pass", ok: true, detail: "loaded" },
        { id: "socket_ipc", status: "pass", ok: true, detail: "ready" },
        { id: "accessibility", status: "fail", ok: false, detail: "not granted", remediation: "grant accessibility" },
        { id: "screen_recording", status: "pass", ok: true, detail: "granted" },
        { id: "code_sign", status: "pass", ok: true, detail: "signed" },
        { id: "lease_state", status: "pass", ok: true, detail: "idle" },
        { id: "daemon_process", status: "pass", ok: true, detail: "pid 123" },
      ],
      remediation: ["grant accessibility"],
    }));

    const summary = await fetchIntelligenceHealthSummary(AUTH, {
      isLocalServer: true,
      localDoctorFn,
      requestFn,
      nowFn: () => new Date("2026-12-28T00:00:00.000Z"),
    });

    expect(summary.status).toBe("ok");
    expect(summary.intelligenceAvailable).toBe(true);
    expect(summary.days).toBe(7);
    expect(summary.firstPassRatePct).toBe(83.3);
    expect(summary.memoryHitRatePct).toBe(75);
    expect(summary.activeOpenCircuits).toBe(1);
    expect(summary.unpricedRunsTotal).toBe(2);
    expect(summary.modeCDoctor.available).toBe(true);
    expect(summary.modeCDoctor.ok).toBe(false);
    expect(summary.modeCDoctor.passedCount).toBe(6);
    expect(summary.modeCDoctor.totalCount).toBe(7);
    expect(summary.modeCDoctor.failedCheckIds).toEqual(["accessibility"]);
    expect(summary.fetchedAt).toBe("2026-12-28T00:00:00.000Z");
    expect(localDoctorFn).toHaveBeenCalledTimes(1);
  });

  it("degrades gracefully on 404 from older servers without throwing", async () => {
    const requestFn = vi.fn<IntelligenceHttpRequestFn>(async () => ({
      statusCode: 404,
      headers: {},
      body: JSON.stringify({ ok: false, error: { code: "not_found", message: "unknown" } }),
    }));

    const summary = await fetchIntelligenceHealthSummary(AUTH, {
      isLocalServer: false,
      requestFn,
    });

    expect(summary.status).toBe("unavailable");
    expect(summary.intelligenceAvailable).toBe(false);
    expect(summary.firstPassRatePct).toBeNull();
    expect(summary.memoryHitRatePct).toBeNull();
    expect(summary.activeOpenCircuits).toBe(0);
    expect(summary.unpricedRunsTotal).toBe(0);
    expect(summary.modeCDoctor.available).toBe(false);
    expect(summary.modeCDoctor.totalCount).toBe(0);
  });

  it("returns partial status when intelligence metrics succeed and remote Mode C doctor returns 404", async () => {
    const requestFn = vi.fn<IntelligenceHttpRequestFn>(async (opts) => {
      if (opts.url.endsWith("/api/v1/metrics/intelligence_loop")) {
        return okResponse({
          days: 7,
          task_quality: {
            first_pass_rate: { insufficient: true, n: 0 },
            unpriced_runs: { total: 0, rate: 0 },
          },
          bot_memory: {
            hit_rate: { eligible_turns: 0, injected_turns: 0, ratio: 0 },
          },
          smart_routing_health: {
            active_open_circuits: 0,
          },
        });
      }
      return { statusCode: 404, headers: {}, body: "" };
    });

    const summary = await fetchIntelligenceHealthSummary(AUTH, {
      isLocalServer: false,
      requestFn,
    });

    expect(summary.status).toBe("partial");
    expect(summary.intelligenceAvailable).toBe(true);
    expect(summary.firstPassRatePct).toBeNull();
    expect(summary.memoryHitRatePct).toBeNull();
    expect(summary.modeCDoctor.available).toBe(false);
  });

  it("degrades when local doctor times out", async () => {
    const requestFn = vi.fn<IntelligenceHttpRequestFn>(async () => ({
      statusCode: 501,
      headers: {},
      body: "",
    }));
    const slowDoctor = vi.fn(
      () =>
        new Promise<DesktopDoctorReport>((resolve) => {
          setTimeout(() => resolve({ ok: true, checks: [], remediation: [] }), 500);
        }),
    );

    const summary = await fetchIntelligenceHealthSummary(AUTH, {
      isLocalServer: true,
      timeoutMs: 100,
      localDoctorFn: slowDoctor,
      requestFn,
    });

    expect(summary.status).toBe("unavailable");
    expect(summary.modeCDoctor.available).toBe(false);
  });

  it("caches results within TTL and refreshes after expiration", async () => {
    let now = 1_000;
    const cache = createIntelligenceHealthCache(15_000, () => now);
    const loader = vi.fn(async () => ({
      status: "ok" as const,
      intelligenceAvailable: true,
      days: 7,
      firstPassRatePct: 90,
      memoryHitRatePct: 80,
      activeOpenCircuits: 0,
      unpricedRunsTotal: 0,
      modeCDoctor: {
        available: true,
        ok: true,
        passedCount: 7,
        totalCount: 7,
        failedCheckIds: [],
        checks: [],
      },
      fetchedAt: new Date(now).toISOString(),
    }));

    const first = await cache.get("local", loader);
    now = 10_000;
    const second = await cache.get("local", loader);
    expect(first).toBe(second);
    expect(loader).toHaveBeenCalledTimes(1);

    now = 17_000;
    await cache.get("local", loader);
    expect(loader).toHaveBeenCalledTimes(2);
  });
});
