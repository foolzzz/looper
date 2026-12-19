// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  applyLiveWorkerDelta,
  clearLiveWorkerPanelCache,
  LiveWorkerPanel,
  MAX_LIVE_WORKER_EVENT_CHARS,
  MAX_LIVE_WORKER_EVENTS,
  MAX_LIVE_WORKER_ROOM_MESSAGES,
} from "@/components/live-worker-panel";
import type { LiveWorkerDetail, LiveWorkerSummary } from "@/lib/api-live-workers";
import { createRealtimeHub } from "@/lib/realtime-hub";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

class MockEventSource {
  static instances: MockEventSource[] = [];
  readonly url: string;
  readonly init: EventSourceInit;
  closed = false;
  private listeners = new Map<string, Set<EventListener>>();

  constructor(url: string, init: EventSourceInit = {}) {
    this.url = url;
    this.init = init;
    MockEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: EventListener): void {
    let set = this.listeners.get(type);
    if (!set) {
      set = new Set();
      this.listeners.set(type, set);
    }
    set.add(listener);
  }

  removeEventListener(type: string, listener: EventListener): void {
    this.listeners.get(type)?.delete(listener);
  }

  close(): void {
    this.closed = true;
  }

  emitOpen(): void {
    for (const cb of [...(this.listeners.get("open") ?? [])]) cb(new Event("open"));
  }

  emitError(): void {
    for (const cb of [...(this.listeners.get("error") ?? [])]) cb(new Event("error"));
  }

  emit(type: string, data: unknown): void {
    const ev = new MessageEvent(type, { data: JSON.stringify(data) });
    for (const cb of [...(this.listeners.get(type) ?? [])]) cb(ev);
  }
}

function makeWorker(overrides: Partial<LiveWorkerDetail> = {}): LiveWorkerDetail {
  return {
    dispatch_id: "dw-1",
    task_id: "task-1",
    manager_id: "manager",
    seat_key: "worker-a",
    role_kind: "work",
    role_key: "frontend",
    role_charter: "Own web/",
    title: "Implement realtime SSE",
    state: "working",
    transport_mode: "duplex_chat",
    worktree_mode: "worktree",
    work_dir: "/workspace/web",
    owned_paths: ["web/src/"],
    turn_count: 1,
    cached_input_tokens: 800,
    total_input_tokens: 1000,
    cache_hit_ratio: 0.8,
    review_mode: "async",
    review_verdict: null,
    last_reviewed_sha: null,
    fast_fix_rounds: 0,
    last_outcome: null,
    last_summary: null,
    files_modified: [],
    keep_open: true,
    idle_expires_at: null,
    created_at: "2026-12-18T09:00:00Z",
    updated_at: "2026-12-18T09:00:00Z",
    ended_at: null,
    ...overrides,
  };
}

describe("LiveWorkerPanel realtime SSE push", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.useFakeTimers();
    clearLiveWorkerPanelCache();
    MockEventSource.instances = [];
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("streams live_worker.delta and live_worker.state with ZERO periodic polling while SSE is open", async () => {
    const worker = makeWorker();
    const readCalls: string[] = [];

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/live_workers/read")) {
        readCalls.push(url);
        return new Response(
          JSON.stringify({
            status: "ok",
            result: { worker, events: [], room_messages: [] },
          }),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    const hub = createRealtimeHub({
      backoffMs: [30_000],
      eventSourceFactory: (url, init) => new MockEventSource(url, init) as unknown as EventSource,
    });
    const onWorkerUpdated = vi.fn<(w: LiveWorkerSummary) => void>();

    await act(async () => {
      root.render(
        <LiveWorkerPanel
          taskId="task-1"
          worker={worker}
          hub={hub}
          onWorkerUpdated={onWorkerUpdated}
        />,
      );
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    const es = MockEventSource.instances[0];
    expect(es).toBeDefined();
    act(() => {
      es.emitOpen();
    });

    // Initial snapshot read happened once
    expect(readCalls).toHaveLength(1);

    // Advance 30s while SSE is open -> ZERO periodic polling!
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(readCalls).toHaveLength(1);

    // Stream thinking + coalesced assistant deltas + tool_start -> tool_end in-place
    act(() => {
      es.emit("live_worker.delta", {
        type: "live_worker.delta",
        task_id: "task-1",
        dispatch_id: "dw-1",
        seat_key: "worker-a",
        kind: "thinking",
        text: "Checking SSE hub ",
        ts: "2026-12-18T09:00:01Z",
      });
      es.emit("live_worker.delta", {
        type: "live_worker.delta",
        task_id: "task-1",
        dispatch_id: "dw-1",
        seat_key: "worker-a",
        kind: "thinking",
        text: "and polling sites",
        ts: "2026-12-18T09:00:02Z",
      });
      es.emit("live_worker.delta", {
        type: "live_worker.delta",
        task_id: "task-1",
        dispatch_id: "dw-1",
        seat_key: "worker-a",
        kind: "tool_start",
        text: "Running vitest",
        meta: { tool_use_id: "tu-99", name: "Bash", label: "Running vitest" },
        ts: "2026-12-18T09:00:03Z",
      });
      es.emit("live_worker.delta", {
        type: "live_worker.delta",
        task_id: "task-1",
        dispatch_id: "dw-1",
        seat_key: "worker-a",
        kind: "tool_end",
        text: "vitest passed (13/13)",
        meta: { tool_use_id: "tu-99", name: "Bash" },
        ts: "2026-12-18T09:00:04Z",
      });
      es.emit("live_worker.delta", {
        type: "live_worker.delta",
        task_id: "task-1",
        dispatch_id: "dw-1",
        seat_key: "worker-a",
        kind: "assistant",
        text: "Hello ",
        ts: "2026-12-18T09:00:05Z",
      });
      es.emit("live_worker.delta", {
        type: "live_worker.delta",
        task_id: "task-1",
        dispatch_id: "dw-1",
        seat_key: "worker-a",
        kind: "assistant",
        text: "world!",
        ts: "2026-12-18T09:00:06Z",
      });
      // Unrelated dispatch_id is ignored
      es.emit("live_worker.delta", {
        type: "live_worker.delta",
        task_id: "task-1",
        dispatch_id: "dw-other",
        seat_key: "worker-b",
        kind: "assistant",
        text: "SHOULD_NOT_APPEAR",
        ts: "2026-12-18T09:00:06Z",
      });
    });

    // Zero additional HTTP reads!
    expect(readCalls).toHaveLength(1);
    expect(host.querySelectorAll('[data-live-worker-event="thinking"]')).toHaveLength(1);
    expect(host.textContent).toContain("Checking SSE hub and polling sites");
    // tool_start + tool_end merged in-place into ONE tool item
    expect(host.querySelectorAll('[data-live-worker-event="tool"]')).toHaveLength(1);
    expect(host.textContent).toContain("vitest passed (13/13)");
    // Coalesced assistant output into ONE item
    expect(host.querySelectorAll('[data-live-worker-event="assistant"]')).toHaveLength(1);
    expect(host.textContent).toContain("Hello world!");
    expect(host.textContent).not.toContain("SHOULD_NOT_APPEAR");

    // live_worker.state patches state & cache ratio in-place
    act(() => {
      es.emit("live_worker.state", {
        type: "live_worker.state",
        task_id: "task-1",
        dispatch_id: "dw-1",
        seat_key: "worker-a",
        state: "idle",
        worker: makeWorker({
          state: "idle",
          turn_count: 2,
          cached_input_tokens: 950,
          total_input_tokens: 1000,
          cache_hit_ratio: 0.95,
        }),
        ts: "2026-12-18T09:00:07Z",
      });
    });
    expect(host.querySelector('[data-live-worker-state="idle"]')).not.toBeNull();
    expect(host.querySelector('[data-live-worker-cache-badge]')?.textContent).toContain("95%");

    hub.destroy();
  });

  it("falls back to 10s polling ONLY when SSE disconnects while working", async () => {
    const worker = makeWorker({ state: "working" });
    let reads = 0;

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/live_workers/read")) {
        reads += 1;
        return new Response(
          JSON.stringify({ status: "ok", result: { worker, events: [], room_messages: [] } }),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    const hub = createRealtimeHub({
      backoffMs: [60_000],
      eventSourceFactory: (url, init) => new MockEventSource(url, init) as unknown as EventSource,
    });

    await act(async () => {
      root.render(<LiveWorkerPanel taskId="task-1" worker={worker} hub={hub} />);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    const es = MockEventSource.instances[0];
    act(() => es.emitOpen());
    expect(reads).toBe(1);

    // Disconnect SSE -> 10s fallback triggers a read
    act(() => es.emitError());
    await act(async () => {
      await vi.advanceTimersByTimeAsync(9999);
    });
    expect(reads).toBe(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(reads).toBe(2);

    hub.destroy();
  });

  it("ignores empty streaming deltas and bounds events, streaming text length, and room messages", async () => {
    // Empty assistant / thinking deltas do not append blank cards
    let evs = applyLiveWorkerDelta([], {
      type: "live_worker.delta",
      task_id: "task-1",
      dispatch_id: "dw-1",
      seat_key: "worker-a",
      kind: "assistant",
      text: "",
    });
    evs = applyLiveWorkerDelta(evs, {
      type: "live_worker.delta",
      task_id: "task-1",
      dispatch_id: "dw-1",
      seat_key: "worker-a",
      kind: "thinking",
      text: "",
    });
    expect(evs).toHaveLength(0);

    // Merged streaming text is capped to MAX_LIVE_WORKER_EVENT_CHARS with "…\n" prefix
    evs = applyLiveWorkerDelta(evs, {
      type: "live_worker.delta",
      task_id: "task-1",
      dispatch_id: "dw-1",
      seat_key: "worker-a",
      kind: "assistant",
      text: "a".repeat(MAX_LIVE_WORKER_EVENT_CHARS),
    });
    evs = applyLiveWorkerDelta(evs, {
      type: "live_worker.delta",
      task_id: "task-1",
      dispatch_id: "dw-1",
      seat_key: "worker-a",
      kind: "assistant",
      text: "END_CHUNK",
    });
    expect(evs).toHaveLength(1);
    expect(evs[0].text.length).toBe(MAX_LIVE_WORKER_EVENT_CHARS);
    expect(evs[0].text.startsWith("…\n")).toBe(true);
    expect(evs[0].text.endsWith("END_CHUNK")).toBe(true);

    // Event buffer is bounded to MAX_LIVE_WORKER_EVENTS
    let bounded = evs;
    for (let i = 0; i < MAX_LIVE_WORKER_EVENTS + 35; i += 1) {
      bounded = applyLiveWorkerDelta(bounded, {
        type: "live_worker.delta",
        task_id: "task-1",
        dispatch_id: "dw-1",
        seat_key: "worker-a",
        kind: "steer",
        text: `msg-${i}`,
      });
    }
    expect(bounded).toHaveLength(MAX_LIVE_WORKER_EVENTS);
    expect(bounded[bounded.length - 1].text).toBe(`msg-${MAX_LIVE_WORKER_EVENTS + 34}`);

    // Room messages pushed via SSE are bounded to MAX_LIVE_WORKER_ROOM_MESSAGES
    const worker = makeWorker();
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(JSON.stringify({ status: "ok", result: { worker, events: [], room_messages: [] } }), { status: 200 }),
    ));
    const hub = createRealtimeHub({
      eventSourceFactory: (url, init) => new MockEventSource(url, init) as unknown as EventSource,
    });
    await act(async () => {
      root.render(<LiveWorkerPanel taskId="task-1" worker={worker} hub={hub} />);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    const es = MockEventSource.instances[0];
    act(() => {
      es.emitOpen();
      for (let i = 1; i <= MAX_LIVE_WORKER_ROOM_MESSAGES + 15; i += 1) {
        es.emit("room.message", {
          type: "room.message",
          task_id: "task-1",
          message_id: i,
          sender: "peer-1",
          kind: "info",
          body: `room-msg-${i}`,
        });
      }
    });
    expect(host.querySelectorAll("[data-live-worker-room-messages] li")).toHaveLength(MAX_LIVE_WORKER_ROOM_MESSAGES);
    expect(host.textContent).toContain(`room-msg-${MAX_LIVE_WORKER_ROOM_MESSAGES + 15}`);
    expect(host.textContent).not.toContain("room-msg-1\n");

    hub.destroy();
  });

  it("preserves cached events and room messages across worker switches with zero loading flash (SWR)", async () => {
    const workerA = makeWorker({ dispatch_id: "dw-a", seat_key: "worker-a", title: "Worker A" });
    const workerB = makeWorker({ dispatch_id: "dw-b", seat_key: "worker-b", title: "Worker B" });
    let resolveRevalidateA: ((res: Response) => void) | null = null;
    let readsA = 0;

    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/v1/live_workers/read")) {
        const body = init?.body ? (JSON.parse(String(init.body)) as { dispatch_id?: string }) : {};
        if (body.dispatch_id === "dw-a") {
          readsA += 1;
          if (readsA === 1) {
            return Promise.resolve(
              new Response(
                JSON.stringify({
                  status: "ok",
                  result: {
                    worker: workerA,
                    events: [
                      { seq: 1, kind: "assistant", text: "Worker A cached output", created_at: "2026-12-18T09:00:01Z" },
                    ],
                    room_messages: [
                      { id: 10, sender_seat: "worker-a", kind: "info", body: "Room note from A", created_at: "2026-12-18T09:00:02Z" },
                    ],
                  },
                }),
                { status: 200 },
              ),
            );
          }
          return new Promise<Response>((resolve) => {
            resolveRevalidateA = resolve;
          });
        }
        return Promise.resolve(
          new Response(
            JSON.stringify({
              status: "ok",
              result: {
                worker: workerB,
                events: [
                  { seq: 1, kind: "assistant", text: "Worker B output", created_at: "2026-12-18T09:00:03Z" },
                ],
                room_messages: [],
              },
            }),
            { status: 200 },
          ),
        );
      }
      return Promise.resolve(new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 }));
    }));

    const hub = createRealtimeHub({
      eventSourceFactory: (url, init) => new MockEventSource(url, init) as unknown as EventSource,
    });

    // 1. Mount Worker A -> loads and caches snapshot.
    await act(async () => {
      root.render(<LiveWorkerPanel taskId="task-1" worker={workerA} hub={hub} />);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(host.textContent).toContain("Worker A cached output");
    expect(host.textContent).toContain("Room note from A");

    // 2. Switch to Worker B -> renders Worker B data.
    await act(async () => {
      root.render(<LiveWorkerPanel taskId="task-1" worker={workerB} hub={hub} />);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(host.textContent).toContain("Worker B output");

    // 3. Switch back to Worker A while background revalidation is still pending ->
    //    MUST render Worker A cached events & room messages immediately at 0ms without loading blank screen!
    await act(async () => {
      root.render(<LiveWorkerPanel taskId="task-1" worker={workerA} hub={hub} />);
    });
    expect(host.textContent).toContain("Worker A cached output");
    expect(host.textContent).toContain("Room note from A");
    expect(host.querySelector('[data-live-worker-loading]')).toBeNull();
    expect(readsA).toBe(2);

    // 4. Background revalidation resolves -> silently updates to latest output.
    await act(async () => {
      resolveRevalidateA?.(
        new Response(
          JSON.stringify({
            status: "ok",
            result: {
              worker: workerA,
              events: [
                { seq: 1, kind: "assistant", text: "Worker A cached output", created_at: "2026-12-18T09:00:01Z" },
                { seq: 2, kind: "assistant", text: "Worker A revalidated update", created_at: "2026-12-18T09:00:05Z" },
              ],
              room_messages: [
                { id: 10, sender_seat: "worker-a", kind: "info", body: "Room note from A", created_at: "2026-12-18T09:00:02Z" },
              ],
            },
          }),
          { status: 200 },
        ),
      );
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(host.textContent).toContain("Worker A revalidated update");

    hub.destroy();
  });

  it("displays collapsible Startup System Prompt, copies without toggling, preserves it across SSE state patches, and handles missing prompt gracefully", async () => {
    const promptText = [
      "You are live seat `worker-a` (role=frontend, kind=work, workspace=worktree).",
      "",
      "## Role Charter",
      "Own web/",
    ].join("\n");
    const workerSummary = makeWorker();
    const workerDetail = makeWorker({ system_prompt: promptText });

    const writeText = vi.fn(async (_text: string) => undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/live_workers/read")) {
        return new Response(
          JSON.stringify({
            status: "ok",
            result: { worker: workerDetail, events: [], room_messages: [] },
          }),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    const hub = createRealtimeHub({
      eventSourceFactory: (url, init) => new MockEventSource(url, init) as unknown as EventSource,
    });

    await act(async () => {
      root.render(<LiveWorkerPanel taskId="task-1" worker={workerSummary} hub={hub} />);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // Collapsed by default with character/line badge
    const toggle = host.querySelector<HTMLButtonElement>("[data-live-worker-system-prompt-toggle]");
    expect(toggle).not.toBeNull();
    expect(toggle?.getAttribute("aria-expanded")).toBe("false");
    expect(host.querySelector("[data-live-worker-system-prompt-text]")).toBeNull();
    expect(host.querySelector("[data-live-worker-system-prompt-badge]")?.textContent).toContain(
      String(promptText.length),
    );

    // Click Copy while collapsed -> copies exact prompt and keeps collapsed
    const copyBtn = host.querySelector<HTMLButtonElement>("[data-live-worker-system-prompt-copy]");
    expect(copyBtn).not.toBeNull();
    await act(async () => {
      copyBtn?.click();
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledWith(promptText);
    expect(toggle?.getAttribute("aria-expanded")).toBe("false");
    expect(copyBtn?.textContent).toMatch(/已复制|Copied/);

    // Expand -> shows exact verbatim monospace prompt
    await act(async () => {
      toggle?.click();
    });
    expect(toggle?.getAttribute("aria-expanded")).toBe("true");
    expect(host.querySelector("[data-live-worker-system-prompt-text]")?.textContent).toBe(promptText);

    // Lightweight SSE live_worker.state without system_prompt MUST NOT clobber loaded prompt
    const es = MockEventSource.instances[0];
    act(() => {
      es.emitOpen();
      es.emit("live_worker.state", {
        type: "live_worker.state",
        task_id: "task-1",
        dispatch_id: "dw-1",
        seat_key: "worker-a",
        state: "idle",
        worker: makeWorker({ state: "idle", turn_count: 3 }),
        ts: "2026-12-18T09:05:00Z",
      });
    });
    expect(host.querySelector('[data-live-worker-state="idle"]')).not.toBeNull();
    expect(host.querySelector("[data-live-worker-system-prompt-text]")?.textContent).toBe(promptText);

    hub.destroy();
  });

  it("shows a muted empty notice when system_prompt is null", async () => {
    const workerSummary = makeWorker({ dispatch_id: "dw-legacy", seat_key: "legacy-w" });
    const workerDetail = makeWorker({
      dispatch_id: "dw-legacy",
      seat_key: "legacy-w",
      system_prompt: null,
    });

    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(
        JSON.stringify({
          status: "ok",
          result: { worker: workerDetail, events: [], room_messages: [] },
        }),
        { status: 200 },
      ),
    ));

    const hub = createRealtimeHub({
      eventSourceFactory: (url, init) => new MockEventSource(url, init) as unknown as EventSource,
    });

    await act(async () => {
      root.render(<LiveWorkerPanel taskId="task-1" worker={workerSummary} hub={hub} />);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(host.querySelector("[data-live-worker-system-prompt-copy]")).toBeNull();
    const toggle = host.querySelector<HTMLButtonElement>("[data-live-worker-system-prompt-toggle]");
    await act(async () => {
      toggle?.click();
    });
    const emptyNotice = host.querySelector("[data-live-worker-system-prompt-empty]");
    expect(emptyNotice).not.toBeNull();
    expect(emptyNotice?.textContent).toMatch(/暂无启动 System Prompt 记录|No startup system prompt recorded/);

    // Header exposes direct Agent Trace link pointing to live-<dispatch_id> with task query.
    const traceLink = host.querySelector<HTMLAnchorElement>("[data-live-worker-trace-link]");
    expect(traceLink).not.toBeNull();
    expect(traceLink?.getAttribute("href")).toBe("#history/live-dw-legacy?task=task-1");
    expect(traceLink?.textContent).toMatch(/执行轨迹|Trace/);

    hub.destroy();
  });
});
