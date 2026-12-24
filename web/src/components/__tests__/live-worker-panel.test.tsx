// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  LiveWorkerPanel,
  LiveWorkerReviewToggle,
} from "@/components/live-worker-panel";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle(rounds = 8) {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function setTextareaValue(el: HTMLTextAreaElement, value: string) {
  const descriptor = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value");
  descriptor?.set?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

function makeWorker(overrides: Partial<LiveWorkerSummary> = {}): LiveWorkerSummary {
  return {
    dispatch_id: "dsp-backend-1",
    task_id: "task-live-1",
    manager_id: "manager-core",
    seat_key: "backend@w1",
    role_kind: "work",
    role_key: "backend",
    role_charter: "Own API endpoints and PostgreSQL persistence.",
    title: "Implement live worker endpoints",
    state: "working",
    transport_mode: "duplex_chat",
    worktree_mode: "worktree",
    work_dir: "/repo/service-api",
    owned_paths: ["src/api/", "src/db/"],
    turn_count: 3,
    cached_input_tokens: 8200,
    total_input_tokens: 10000,
    cache_hit_ratio: 0.82,
    review_mode: "on_demand",
    review_verdict: null,
    last_reviewed_sha: "abc123456789def0",
    fast_fix_rounds: 1,
    last_outcome: null,
    last_summary: "Added list/read endpoints and unit tests.",
    files_modified: ["src/api/live_workers.py", "tests/test_live_workers.py"],
    keep_open: true,
    idle_expires_at: "2026-12-18T08:00:00Z",
    created_at: "2026-12-18T04:00:00Z",
    updated_at: "2026-12-18T04:10:00Z",
    ended_at: null,
    ...overrides,
  };
}

beforeEach(() => {
  window.localStorage.clear();
  applyLocale("zh");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("LiveWorkerPanel", () => {
  it("renders zh/en header badges, keeps metadata collapsed by default, and expands metadata on toggle", async () => {
    const worker = makeWorker();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).includes("/live_workers/read")) {
          return Response.json({
            status: "ok",
            result: {
              worker: { ...worker, spec: "Build typed endpoints with validation." },
              events: [
                {
                  seq: 1,
                  kind: "assistant",
                  text: "Inspecting existing route registrations.",
                  created_at: "2026-12-18T04:01:00Z",
                },
                {
                  seq: 2,
                  kind: "tool",
                  text: "pytest tests/test_live_workers.py",
                  created_at: "2026-12-18T04:02:00Z",
                },
              ],
              room_messages: [
                {
                  id: 11,
                  sender_seat: "frontend@w2",
                  kind: "interface",
                  body: "Confirmed response schema for list endpoint.",
                  created_at: "2026-12-18T04:03:00Z",
                },
              ],
            },
          });
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );

    await act(async () => {
      root.render(<LiveWorkerPanel taskId="task-live-1" worker={worker} />);
    });
    await settle();

    expect(host.querySelector("[data-live-worker-seat-badge]")?.textContent).toContain("backend@w1");
    const stateBadge = host.querySelector("[data-live-worker-state]");
    expect(stateBadge?.textContent).toContain("工作中");
    const workingSpinner = stateBadge?.querySelector('[data-live-worker-spinner="working"]');
    expect(workingSpinner?.tagName.toLowerCase()).toBe("svg");
    expect(workingSpinner?.getAttribute("class")).toContain("animate-spin");
    expect(stateBadge?.querySelector(".bg-success")).toBeNull();
    expect(host.textContent).toContain("双工 Chat");
    expect(host.textContent).toContain("3 轮");
    expect(host.querySelector("[data-live-worker-cache-badge]")?.textContent).toContain("缓存 82%");
    expect(host.querySelector("[data-live-worker-files]")?.textContent).toContain("src/api/live_workers.py");
    expect(host.querySelector("[data-live-worker-events]")?.textContent).toContain("Inspecting existing route registrations.");
    expect(host.querySelector("[data-live-worker-room-messages]")?.textContent).toContain("frontend@w2");
    expect(host.querySelector("[data-live-worker-room-messages]")?.textContent).toContain("接口契约");

    // Low-frequency metadata is collapsed by default.
    const toggle = host.querySelector<HTMLButtonElement>("[data-live-worker-details-toggle]")!;
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(host.querySelector("[data-live-worker-details]")).toBeNull();
    expect(host.textContent).not.toContain("Own API endpoints and PostgreSQL persistence.");

    // Expanding reveals charter, owned_paths, worktree_mode, work_dir, last_reviewed_sha, spec.
    await act(async () => {
      toggle.click();
    });
    await settle();

    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    const details = host.querySelector("[data-live-worker-details]")!;
    expect(details).not.toBeNull();
    expect(details.textContent).toContain("Own API endpoints and PostgreSQL persistence.");
    expect(details.textContent).toContain("src/api/");
    expect(details.textContent).toContain("worktree");
    expect(details.textContent).toContain("/repo/service-api");
    expect(details.textContent).toContain("abc123456789");
    expect(details.textContent).toContain("Build typed endpoints with validation.");

    // English locale renders clean English labels.
    await act(async () => {
      applyLocale("en");
      root.render(<LiveWorkerPanel taskId="task-live-1" worker={worker} />);
    });
    await settle();
    expect(host.querySelector("[data-live-worker-state]")?.textContent).toContain("Working");
    expect(host.querySelector("[data-live-worker-cache-badge]")?.textContent).toContain("Cache 82%");
    expect(host.querySelector("[data-live-worker-room-messages]")?.textContent).toContain("Interface");
    expect(host.textContent).toContain("Duplex Chat");
    expect(host.textContent).toContain("3 turns");
    expect(host.querySelector("[data-live-worker-steer]")?.textContent).toContain("Send / Steer");
    expect(host.querySelector("[data-live-worker-interrupt]")?.textContent).toContain("Interrupt & Redirect");
  });

  it("sends steer and interrupt instructions with exact delivery/interrupt payload and handles release", async () => {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    const worker = makeWorker({ state: "working" });
    const onWorkersChanged = vi.fn();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        calls.push({ url: String(url), body });
        if (String(url).includes("/live_workers/read")) {
          return Response.json({
            status: "ok",
            result: { worker, events: [], room_messages: [] },
          });
        }
        if (String(url).includes("/live_workers/send")) {
          return Response.json({
            status: "ok",
            result: {
              task_id: body.task_id,
              to: body.to,
              matched_dispatches: [worker.dispatch_id],
              delivery_mode: body.delivery,
              interrupt_status: body.interrupt ? "interrupted" : "steered",
              message_id: 42,
            },
          });
        }
        if (String(url).includes("/live_workers/stop")) {
          return Response.json({
            status: "ok",
            result: {
              task_id: body.task_id,
              stopped: [{ dispatch_id: worker.dispatch_id, seat_key: worker.seat_key, state: "released" }],
            },
          });
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );

    await act(async () => {
      root.render(
        <LiveWorkerPanel
          taskId="task-live-1"
          worker={worker}
          onWorkersChanged={onWorkersChanged}
        />,
      );
    });
    await settle();

    const textarea = host.querySelector<HTMLTextAreaElement>("textarea")!;
    const steerBtn = host.querySelector<HTMLButtonElement>("[data-live-worker-steer]")!;
    const interruptBtn = host.querySelector<HTMLButtonElement>("[data-live-worker-interrupt]")!;

    // 1. Steer send
    await act(async () => {
      setTextareaValue(textarea, "请顺带补充空列表边界单测");
    });
    await act(async () => {
      steerBtn.click();
    });
    await settle();

    const steerCall = calls.find(
      (c) => c.url.includes("/live_workers/send") && c.body.delivery === "steer",
    );
    expect(steerCall?.body).toEqual({
      task_id: "task-live-1",
      to: "backend@w1",
      body: "请顺带补充空列表边界单测",
      kind: "instruct",
      delivery: "steer",
      interrupt: false,
    });
    expect(host.querySelector("[data-live-worker-notice]")?.textContent).toContain("追改");
    expect(textarea.value).toBe("");

    // 2. Interrupt send
    await act(async () => {
      setTextareaValue(textarea, "先停下当前重构，改成最小补丁");
    });
    await act(async () => {
      interruptBtn.click();
    });
    await settle();

    const interruptCall = calls.find(
      (c) => c.url.includes("/live_workers/send") && c.body.delivery === "interrupt",
    );
    expect(interruptCall?.body).toEqual({
      task_id: "task-live-1",
      to: "backend@w1",
      body: "先停下当前重构，改成最小补丁",
      kind: "instruct",
      delivery: "interrupt",
      interrupt: true,
    });
    expect(host.querySelector("[data-live-worker-notice]")?.textContent).toContain("打断");

    // 3. Release action
    const releaseBtn = host.querySelector<HTMLButtonElement>("[data-live-worker-release]")!;
    await act(async () => {
      releaseBtn.click();
    });
    await settle();

    const stopCall = calls.find((c) => c.url.includes("/live_workers/stop"));
    expect(stopCall?.body).toEqual({
      task_id: "task-live-1",
      dispatch_id: "dsp-backend-1",
      action: "release",
    });
    expect(host.querySelector("[data-live-worker-state]")?.getAttribute("data-live-worker-state")).toBe("released");
    expect(onWorkersChanged).toHaveBeenCalled();
  });

  it("renders async shadow reviewer badge, verdict pill, disables interrupt when idle, and supports dismissible error alerts", async () => {
    const reviewer = makeWorker({
      dispatch_id: "dsp-rev-1",
      seat_key: "reviewer@r1",
      role_kind: "review",
      role_key: "reviewer",
      state: "idle",
      review_mode: "async",
      review_verdict: "changes_requested",
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).includes("/live_workers/read")) {
          return Response.json(
            { status: "error", error: { code: "unavailable", message: "Worker stream temporarily offline" } },
            { status: 503 },
          );
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );

    await act(async () => {
      root.render(<LiveWorkerPanel taskId="task-live-1" worker={reviewer} />);
    });
    await settle();

    expect(host.querySelector("[data-live-worker-review-badge]")?.textContent).toContain("异步跟审");
    expect(host.querySelector("[data-live-worker-verdict]")?.textContent).toContain("需修改");
    expect(host.querySelector("[data-live-worker-state]")?.textContent).toContain("待命保活");

    // Interrupt button stays disabled when worker is idle even with draft text.
    const textarea = host.querySelector<HTMLTextAreaElement>("textarea")!;
    await act(async () => {
      setTextareaValue(textarea, "请复核最新提交");
    });
    expect(host.querySelector<HTMLButtonElement>("[data-live-worker-interrupt]")?.disabled).toBe(true);
    expect(host.querySelector<HTMLButtonElement>("[data-live-worker-steer]")?.disabled).toBe(false);

    // Dismissible error alert appears and closes cleanly on click.
    const errorBanner = host.querySelector("[data-live-worker-error]");
    expect(errorBanner?.textContent).toContain("Worker stream temporarily offline");
    const dismissBtn = host.querySelector<HTMLButtonElement>('button[aria-label="关闭错误提示"]')!;
    await act(async () => {
      dismissBtn.click();
    });
    await settle();
    expect(host.querySelector("[data-live-worker-error]")).toBeNull();
  });
});

describe("LiveWorkerReviewToggle", () => {
  it("defaults to Review: Off and calls POST /api/v1/live_workers/set_review for both per-task and apply_globally", async () => {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    const onReviewChanged = vi.fn();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        calls.push({ url: String(url), body });
        if (String(url).includes("/live_workers/set_review")) {
          const enabled = Boolean(body.enabled);
          const applyGlobally = Boolean(body.apply_globally);
          return Response.json({
            status: "ok",
            result: {
              task_id: body.task_id ?? null,
              review_enabled: enabled,
              global_review_enabled: applyGlobally ? enabled : false,
              task_review_override: applyGlobally ? null : enabled,
              reviewer_dispatch_id: enabled ? "dsp-rev-auto" : null,
            },
          });
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );

    // English default rendering: Review: Off
    applyLocale("en");
    await act(async () => {
      root.render(
        <LiveWorkerReviewToggle
          taskId="task-live-1"
          reviewEnabled={false}
          globalReviewEnabled={false}
          onReviewChanged={onReviewChanged}
        />,
      );
    });
    await settle();

    const toggleBtn = host.querySelector<HTMLButtonElement>("[data-live-worker-review-toggle]")!;
    expect(toggleBtn.textContent).toContain("Review: Off");
    expect(toggleBtn.getAttribute("aria-pressed")).toBe("false");

    // Toggle per-task review ON
    await act(async () => {
      toggleBtn.click();
    });
    await settle();

    expect(calls[0]).toEqual({
      url: "/api/v1/live_workers/set_review",
      body: { task_id: "task-live-1", enabled: true },
    });
    expect(onReviewChanged).toHaveBeenCalledWith(
      expect.objectContaining({
        task_id: "task-live-1",
        review_enabled: true,
        reviewer_dispatch_id: "dsp-rev-auto",
      }),
    );

    // Re-render in zh with reviewEnabled=true -> shows 自动跟审: 异步开, then click 设为全局默认
    await act(async () => {
      applyLocale("zh");
      root.render(
        <LiveWorkerReviewToggle
          taskId="task-live-1"
          reviewEnabled={true}
          globalReviewEnabled={false}
          onReviewChanged={onReviewChanged}
        />,
      );
    });
    await settle();

    expect(host.querySelector("[data-live-worker-review-toggle]")?.textContent).toContain("自动跟审: 异步开");
    const globalBtn = host.querySelector<HTMLButtonElement>("[data-live-worker-review-global]")!;
    expect(globalBtn.textContent).toContain("设为全局默认");

    await act(async () => {
      globalBtn.click();
    });
    await settle();

    expect(calls[1]).toEqual({
      url: "/api/v1/live_workers/set_review",
      body: { task_id: "task-live-1", enabled: true, apply_globally: true },
    });
    expect(host.querySelector("[data-live-worker-review-notice]")?.textContent).toContain("全局默认");
  });
});
