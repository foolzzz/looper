// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LlmTraceInspector } from "@/components/llm-trace-inspector";
import {
  diffLlmTraceTurns,
  fetchLlmTraceRequestDetail,
  fetchLlmTraceWaterfall,
  searchLlmTraces,
} from "@/lib/api-llm-traces";
import { V1Error } from "@/lib/v1";

vi.mock("@/lib/api-llm-traces", async (original) => ({
  ...(await original<typeof import("@/lib/api-llm-traces")>()),
  fetchLlmTraceWaterfall: vi.fn(),
  fetchLlmTraceRequestDetail: vi.fn(),
  diffLlmTraceTurns: vi.fn(),
  searchLlmTraces: vi.fn(),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("LlmTraceInspector", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);

    vi.mocked(fetchLlmTraceWaterfall).mockResolvedValue({
      task_id: "task-1",
      axis_start_at: "2027-01-01T00:00:00Z",
      axis_end_at: "2027-01-01T00:00:05Z",
      total_duration_ms: 5000,
      dedup_stats: {
        logical_bytes: 500_000,
        compressed_bytes: 60_000,
        saving_ratio: 0.88,
      },
      lanes: [
        {
          agent_id: "planner-task-1",
          role: "planner",
          label: "Root Planner",
          parent_agent_id: null,
          spans: [
            {
              request_id: 101,
              turn_index: 1,
              started_at: "2027-01-01T00:00:00Z",
              offset_ms: 0,
              duration_ms: 1200,
              ttfb_ms: 200,
              model: "default-model",
              outcome: "ok",
              has_error: false,
              tool_names: ["read_file"],
              input_tokens: 4000,
              output_tokens: 500,
              cache_read_tokens: 3000,
              cache_write_tokens: 0,
              cache_miss: false,
            },
            {
              request_id: 102,
              turn_index: 2,
              started_at: "2027-01-01T00:00:02Z",
              offset_ms: 2000,
              duration_ms: 1500,
              ttfb_ms: 350,
              model: "default-model",
              outcome: "ok",
              has_error: false,
              tool_names: ["edit_file"],
              input_tokens: 8000,
              output_tokens: 700,
              cache_read_tokens: 0,
              cache_write_tokens: 8000,
              cache_miss: true,
            },
          ],
        },
      ],
    });

    vi.mocked(fetchLlmTraceRequestDetail).mockResolvedValue({
      metadata: {
        id: 102,
        task_id: "task-1",
        agent_id: "planner-task-1",
        route_id: "r1",
        started_at: "2027-01-01T00:00:02Z",
        duration_ms: 1500,
        ttfb_ms: 350,
        model: "default-model",
        status: 200,
        outcome: "ok",
        error: null,
        turn_index: 2,
      },
      system_blocks: ["You are an agent."],
      tools_schema: [{ name: "edit_file", description: "Edit a file" }],
      messages: [{ role: "user", content: "Fix the bug" }],
      thinking_blocks: ["Checking prefix cache"],
      response_blocks: ["Done."],
      usage: {
        input_tokens: 8000,
        output_tokens: 700,
        cache_read_tokens: 0,
        cache_write_tokens: 8000,
      },
      context_window: { used_tokens: 16000, max_tokens: 200000, occupancy_ratio: 0.08 },
      cache: { read_tokens: 0, write_tokens: 8000, hit_ratio: 0, status: "miss" },
      prev_request_id: 101,
      next_request_id: null,
      raw_response_json: { ok: true },
      body_sanitized: true,
    });

    vi.mocked(diffLlmTraceTurns).mockResolvedValue({
      base_request_id: 101,
      target_request_id: 102,
      prefix_broken: true,
      first_diverged_section: "system",
      first_diverged_index: 0,
      token_delta: {
        input_delta: 4000,
        cache_read_delta: -3000,
        cache_write_delta: 8000,
        estimated_bloat_cause: "Dynamic timestamp injected in system prompt",
      },
      sections: {
        system_diff: "-old header\n+new timestamp header",
        tools_added: ["run_tests"],
        tools_removed: [],
        tools_modified: [],
        messages_added_count: 2,
        messages_mutated: [],
      },
    });

    vi.mocked(searchLlmTraces).mockResolvedValue({
      items: [
        {
          id: 102,
          task_id: "task-1",
          agent_id: "planner-task-1",
          route_id: "r1",
          started_at: "2027-01-01T00:00:02Z",
          duration_ms: 1500,
          ttfb_ms: 350,
          model: "default-model",
          status: 200,
          outcome: "ok",
          error: null,
          tool_names: ["edit_file"],
          input_tokens: 8000,
          output_tokens: 700,
          cache_read_tokens: 0,
          cache_write_tokens: 8000,
          cache_hit_ratio: 0,
          cache_miss: true,
          context_window_ratio: 0.08,
          snippet: "Dynamic timestamp injected",
        },
      ],
      next_cursor_id: null,
      total_matched_estimate: 1,
    });
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.clearAllMocks();
  });

  it("renders multi-worker Gantt waterfall, turn detail, prompt diff, search, and modal", async () => {
    await act(async () => {
      root.render(<LlmTraceInspector taskId="task-1" />);
    });

    expect(container.querySelector('[data-trace-waterfall=""]')).not.toBeNull();
    expect(container.querySelector('[data-trace-dedup-stats=""]')?.textContent).toContain("88%");

    // Click span 102 to open per-turn structured viewer
    const spanBtn = container.querySelector<HTMLButtonElement>('[data-trace-span="102"]')!;
    await act(async () => {
      spanBtn.click();
    });

    expect(container.querySelector('[data-trace-turn-detail="102"]')).not.toBeNull();
    expect(container.querySelector('[data-trace-context-bar=""]')?.textContent).toContain("8%");
    expect(container.querySelector('[data-trace-cache-bar=""]')?.textContent).toContain("MISS");

    // Click Diff Prev to load adjacent-turn prompt diff
    const diffBtn = container.querySelector<HTMLButtonElement>('[data-trace-diff-prev=""]')!;
    await act(async () => {
      diffBtn.click();
    });

    expect(diffLlmTraceTurns).toHaveBeenCalledWith({
      base_request_id: 101,
      target_request_id: 102,
    });
    expect(container.querySelector('[data-prefix-broken="true"]')).not.toBeNull();
    expect(container.textContent).toContain("Dynamic timestamp injected in system prompt");

    // Switch diff to split view
    const splitBtn = container.querySelector<HTMLButtonElement>('[data-prompt-diff-mode="split"]')!;
    await act(async () => {
      splitBtn.click();
    });
    expect(splitBtn.getAttribute("aria-pressed")).toBe("true");

    // Expandable modal toggle
    const expandBtn = container.querySelector<HTMLButtonElement>('[data-trace-expand-toggle=""]')!;
    await act(async () => {
      expandBtn.click();
    });
    expect(container.querySelector('[data-trace-modal=""]')).not.toBeNull();
  });

  it("renders fail-closed state when llm_traces endpoint returns 404", async () => {
    vi.mocked(fetchLlmTraceWaterfall).mockRejectedValueOnce(new V1Error(404, "not_found", "Not found"));
    await act(async () => {
      root.render(<LlmTraceInspector taskId="task-missing" />);
    });
    expect(container.querySelector('[data-trace-unavailable=""]')).not.toBeNull();
  });

  it("keeps inspector enabled and shows local error when a single request record is missing or missing body parts", async () => {
    vi.mocked(fetchLlmTraceRequestDetail).mockRejectedValueOnce(
      new V1Error(404, "not_found", "request 102 not found"),
    );
    await act(async () => {
      root.render(<LlmTraceInspector taskId="task-1" initialRequestId="102" />);
    });

    // Must normalize string "102" to numeric 102
    expect(fetchLlmTraceRequestDetail).toHaveBeenCalledWith(
      { request_id: 102, include_raw_json: true },
      expect.any(AbortSignal),
    );
    // Whole inspector must NOT be locked out as feature-disabled
    expect(container.querySelector('[data-trace-unavailable=""]')).toBeNull();
    expect(container.querySelector('[data-trace-detail-error=""]')).not.toBeNull();

    // Missing body part error also stays local with recovery button
    vi.mocked(fetchLlmTraceRequestDetail).mockRejectedValueOnce(
      new V1Error(503, "unavailable", "MissingRequestPart: chunk 2 missing"),
    );
    await act(async () => {
      root.render(<LlmTraceInspector taskId="task-1" initialRequestId={101} />);
    });
    expect(container.querySelector('[data-trace-unavailable=""]')).toBeNull();
    expect(container.querySelector('[data-trace-detail-error=""]')).not.toBeNull();
  });
});
