// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  applyLiveWorkerDelta,
  clearLiveWorkerPanelCache,
  extractToolTimelineEntries,
  LiveWorkerPanel,
} from "@/components/live-worker-panel";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
import { createRealtimeHub } from "@/lib/realtime-hub";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function jsonOk(result: unknown): Response {
  return new Response(JSON.stringify({ status: "ok", result }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

async function settle() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function makeWorker(): LiveWorkerSummary {
  return {
    dispatch_id: "disp_tl_1",
    task_id: "task_tl_1",
    manager_id: "manager",
    seat_key: "coder-1",
    role_kind: "work",
    role_key: "coder",
    role_charter: "Implement UI",
    title: "Track B worker",
    state: "working",
    transport_mode: "duplex_chat",
    worktree_mode: "worktree",
    work_dir: "/repo/wt",
    owned_paths: ["web/**"],
    turn_count: 2,
    cached_input_tokens: 1000,
    total_input_tokens: 2000,
    cache_hit_ratio: 0.5,
    review_mode: "async",
    review_verdict: null,
    last_reviewed_sha: null,
    fast_fix_rounds: 0,
    last_outcome: null,
    last_summary: null,
    files_modified: [],
    keep_open: true,
    idle_expires_at: null,
    created_at: "2026-12-31T00:00:00Z",
    updated_at: "2026-12-31T00:00:01Z",
    ended_at: null,
  };
}

describe("LiveWorkerPanel tool timeline & inline Steer/Queue", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    clearLiveWorkerPanelCache();
    window.localStorage.clear();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  });

  it("normalizes standardized tool_start/tool_end metadata into tool timeline entries", () => {
    let events = applyLiveWorkerDelta([], {
      type: "live_worker.delta",
      task_id: "t1",
      dispatch_id: "d1",
      seat_key: "coder-1",
      kind: "tool_start",
      text: "",
      meta: {
        tool_call_id: "tc_1",
        tool_name: "run_tests",
        args_summary: "vitest run src/lib",
        started_at: "2026-12-31T00:00:00Z",
      },
      ts: "2026-12-31T00:00:00Z",
    });

    events = applyLiveWorkerDelta(events, {
      type: "live_worker.delta",
      task_id: "t1",
      dispatch_id: "d1",
      seat_key: "coder-1",
      kind: "tool_end",
      text: "",
      meta: {
        tool_call_id: "tc_1",
        tool_name: "run_tests",
        elapsed_ms: 142,
        is_error: false,
        result_preview: "All 10 tests passed",
      },
      ts: "2026-12-31T00:00:01Z",
    });

    const timeline = extractToolTimelineEntries(events);
    expect(timeline).toHaveLength(1);
    expect(timeline[0]).toMatchObject({
      id: "tc_1",
      toolName: "run_tests",
      argsSummary: "vitest run src/lib",
      running: false,
      isError: false,
      elapsedMs: 142,
      resultPreview: "All 10 tests passed",
    });
  });

  it("renders expandable tool timeline and sends explicit Queue vs Steer delivery mode", async () => {
    const sentPayloads: Array<Record<string, unknown>> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      if (url.endsWith("/api/v1/live_workers/read")) {
        return jsonOk({
          worker: makeWorker(),
          events: [
            {
              seq: 1,
              kind: "tool",
              text: "read_file",
              created_at: "2026-12-31T00:00:00Z",
              metadata: {
                tool_call_id: "tc_old",
                tool_name: "read_file",
                args_summary: "web/src/App.tsx",
                elapsed_ms: 48,
                is_error: false,
                result_preview: "42 lines read",
                running: false,
              },
            },
          ],
          room_messages: [],
        });
      }
      if (url.endsWith("/api/v1/live_workers/send")) {
        sentPayloads.push(body);
        return jsonOk({
          task_id: "task_tl_1",
          to: "coder-1",
          matched_dispatches: ["disp_tl_1"],
          delivery_mode: "queued",
          fallback_reason: "runtime_no_mid_turn_input",
          interrupt_status: "queued_after_turn",
          message_id: 7,
        });
      }
      return jsonOk({});
    });

    const hub = createRealtimeHub({ persistCursor: false });
    await act(async () => {
      root.render(
        <LiveWorkerPanel taskId="task_tl_1" worker={makeWorker()} hub={hub} />,
      );
    });
    await settle();

    // Tool timeline renders with tool name, args summary, elapsed ms, and expandable result preview
    const timelineEl = host.querySelector("[data-live-worker-tool-timeline]");
    expect(timelineEl?.textContent).toContain("read_file");
    expect(timelineEl?.textContent).toContain("web/src/App.tsx");
    expect(timelineEl?.textContent).toContain("48ms");

    const expandBtn = host.querySelector<HTMLButtonElement>("[data-tool-timeline-expand='tc_old']")!;
    act(() => expandBtn.click());
    expect(host.querySelector("[data-tool-timeline-preview='tc_old']")?.textContent).toContain("42 lines read");

    // Toggle to Queue mode, type instruction, and send
    const queueToggle = host.querySelector<HTMLButtonElement>("[data-live-worker-delivery-toggle='queue']")!;
    act(() => queueToggle.click());

    const textarea = host.querySelector<HTMLTextAreaElement>("footer textarea")!;
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      setter.call(textarea, "Also add dark mode polish");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const sendBtn = host.querySelector<HTMLButtonElement>("[data-live-worker-steer]")!;
    await act(async () => {
      sendBtn.click();
    });
    await settle();

    expect(sentPayloads).toHaveLength(1);
    expect(sentPayloads[0].delivery).toBe("queue");
    expect(host.querySelector("[data-live-worker-notice]")?.textContent).toContain("runtime_no_mid_turn_input");
    hub.destroy();
  });
});
