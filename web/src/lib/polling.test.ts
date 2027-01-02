// @vitest-environment happy-dom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { startPolling, startRealtimeTopic, useRealtimeTopic } from "@/lib/polling";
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

function visibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
  document.dispatchEvent(new Event("visibilitychange"));
}

describe("startPolling", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    visibility("visible");
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("starts the next request only after the previous one settled", async () => {
    const releases: (() => void)[] = [];
    const tick = vi.fn(() => new Promise<void>((resolve) => releases.push(resolve)));
    const stop = startPolling(tick, 2000);
    expect(tick).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(tick).toHaveBeenCalledTimes(1);
    releases[0]();
    await vi.advanceTimersByTimeAsync(1999);
    expect(tick).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(tick).toHaveBeenCalledTimes(2);
    stop();
  });

  it("keeps polling after a failed request", async () => {
    const tick = vi.fn(async () => {
      throw new Error("down");
    });
    const stop = startPolling(tick, 1000);
    await vi.advanceTimersByTimeAsync(2500);
    expect(tick).toHaveBeenCalledTimes(3);
    stop();
  });

  it("stops when a tick answers true", async () => {
    const tick = vi.fn(async () => true);
    startPolling(tick, 1000);
    await vi.advanceTimersByTimeAsync(5000);
    expect(tick).toHaveBeenCalledTimes(1);
  });

  it("pauses while the tab is hidden and resumes at once when visible", async () => {
    const tick = vi.fn(async () => {});
    const stop = startPolling(tick, 1000);
    await vi.advanceTimersByTimeAsync(0);
    expect(tick).toHaveBeenCalledTimes(1);
    visibility("hidden");
    await vi.advanceTimersByTimeAsync(10_000);
    expect(tick).toHaveBeenCalledTimes(1);
    visibility("visible");
    await vi.advanceTimersByTimeAsync(0);
    expect(tick).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1000);
    expect(tick).toHaveBeenCalledTimes(3);
    stop();
  });

  it("does not start a second request when the tab shows during one", async () => {
    const releases: (() => void)[] = [];
    const tick = vi.fn(() => new Promise<void>((resolve) => releases.push(resolve)));
    const stop = startPolling(tick, 1000);
    visibility("hidden");
    visibility("visible");
    expect(tick).toHaveBeenCalledTimes(1);
    stop();
  });

  it("aborts the request in flight and polls no more once stopped", async () => {
    let signal: AbortSignal | undefined;
    const tick = vi.fn((s: AbortSignal) => {
      signal = s;
      return new Promise<void>(() => {});
    });
    const stop = startPolling(tick, 1000);
    expect(signal?.aborted).toBe(false);
    stop();
    expect(signal?.aborted).toBe(true);
    visibility("hidden");
    visibility("visible");
    await vi.advanceTimersByTimeAsync(5000);
    expect(tick).toHaveBeenCalledTimes(1);
  });
});

describe("startRealtimeTopic & useRealtimeTopic", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    MockEventSource.instances = [];
    visibility("visible");
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("runs ZERO periodic polling while SSE is open and coalesces topic events with debounce", async () => {
    const hub = createRealtimeHub({
      eventSourceFactory: (url, init) => new MockEventSource(url, init) as unknown as EventSource,
    });
    const reload = vi.fn(async () => {});
    const stop = startRealtimeTopic(["task.changed"], reload, {
      hub,
      debounceMs: 80,
      fallbackPollMs: 1000,
    });

    const es = MockEventSource.instances[0];
    es.emitOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(1);

    // Advance 60 seconds while SSE is open -> ZERO fallback polls!
    await vi.advanceTimersByTimeAsync(60_000);
    expect(reload).toHaveBeenCalledTimes(1);

    // Burst of 3 events within 80ms -> coalesced into a single reload
    es.emit("task.changed", { type: "task.changed", task_id: "t1" });
    await vi.advanceTimersByTimeAsync(30);
    es.emit("task.changed", { type: "task.changed", task_id: "t2" });
    await vi.advanceTimersByTimeAsync(30);
    es.emit("task.changed", { type: "task.changed", task_id: "t3" });
    await vi.advanceTimersByTimeAsync(79);
    expect(reload).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(reload).toHaveBeenCalledTimes(2);

    // Unsubscribed topic is ignored
    es.emit("gate.changed", { type: "gate.changed" });
    await vi.advanceTimersByTimeAsync(200);
    expect(reload).toHaveBeenCalledTimes(2);

    // resync_required triggers debounced reload
    es.emit("resync_required", { reason: "epoch_changed", server_epoch: "e2", seq: 1 });
    await vi.advanceTimersByTimeAsync(80);
    expect(reload).toHaveBeenCalledTimes(3);

    stop();
    hub.destroy();
  });

  it("activates fallback polling ONLY when disconnected and immediately clears it on SSE open + triggers catch-up reload", async () => {
    const hub = createRealtimeHub({
      backoffMs: [10_000],
      eventSourceFactory: (url, init) => new MockEventSource(url, init) as unknown as EventSource,
    });
    const reload = vi.fn(async () => {});
    const stop = startRealtimeTopic(["gate.changed"], reload, {
      hub,
      debounceMs: 50,
      fallbackPollMs: 2000,
    });

    const es0 = MockEventSource.instances[0];
    es0.emitOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(1);

    // Disconnect SSE -> fallback timer activates every 2000ms
    es0.emitError();
    await vi.advanceTimersByTimeAsync(2000);
    expect(reload).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(2000);
    expect(reload).toHaveBeenCalledTimes(3);

    // Reconnect SSE (after backoff 10s total -> 6s left) -> fallback clears and catch-up reload fires
    await vi.advanceTimersByTimeAsync(6000);
    const es1 = MockEventSource.instances[1];
    expect(es1).toBeDefined();
    const countBeforeOpen = reload.mock.calls.length;
    es1.emitOpen();
    await vi.advanceTimersByTimeAsync(50);
    expect(reload).toHaveBeenCalledTimes(countBeforeOpen + 1);

    // Once open again, 30s passes with ZERO fallback polls
    await vi.advanceTimersByTimeAsync(30_000);
    expect(reload).toHaveBeenCalledTimes(countBeforeOpen + 1);

    stop();
    hub.destroy();
  });

  it("works via useRealtimeTopic React hook with filter and enabled toggle", async () => {
    const hub = createRealtimeHub({
      eventSourceFactory: (url, init) => new MockEventSource(url, init) as unknown as EventSource,
    });
    const reload = vi.fn(async () => {});
    const host = document.createElement("div");
    document.body.appendChild(host);
    const root: Root = createRoot(host);

    function Harness({ taskId, enabled }: { taskId: string; enabled: boolean }) {
      useRealtimeTopic(["task.changed"], reload, {
        hub,
        enabled,
        debounceMs: 40,
        fallbackPollMs: 5000,
        filter: (_topic, data) => data.task_id === taskId,
        deps: [taskId],
      });
      return null;
    }

    await act(async () => {
      root.render(createElement(Harness, { taskId: "t1", enabled: true }));
    });
    const es = MockEventSource.instances[0];
    es.emitOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(1);

    // Different task_id filtered out
    es.emit("task.changed", { task_id: "t2" });
    await vi.advanceTimersByTimeAsync(100);
    expect(reload).toHaveBeenCalledTimes(1);

    // Matching task_id triggers reload
    es.emit("task.changed", { task_id: "t1" });
    await vi.advanceTimersByTimeAsync(40);
    expect(reload).toHaveBeenCalledTimes(2);

    // Disabling unsubscribes
    await act(async () => {
      root.render(createElement(Harness, { taskId: "t1", enabled: false }));
    });
    es.emit("task.changed", { task_id: "t1" });
    await vi.advanceTimersByTimeAsync(100);
    expect(reload).toHaveBeenCalledTimes(2);

    act(() => root.unmount());
    host.remove();
    hub.destroy();
  });

  it("flushes a catch-up reload when tab becomes visible after events arrived while hidden", async () => {
    const hub = createRealtimeHub({
      eventSourceFactory: (url, init) => new MockEventSource(url, init) as unknown as EventSource,
    });
    const reload = vi.fn(async () => {});
    const stop = startRealtimeTopic(["task.changed"], reload, {
      hub,
      debounceMs: 80,
      fallbackPollMs: 5000,
    });

    const es = MockEventSource.instances[0];
    es.emitOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(1);

    // Hide tab while SSE remains open and receive an event
    visibility("hidden");
    es.emit("task.changed", { type: "task.changed", task_id: "t1" });
    await vi.advanceTimersByTimeAsync(500);
    expect(reload).toHaveBeenCalledTimes(1);

    // Returning to visible must trigger one catch-up reload immediately
    visibility("visible");
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(2);

    // Same for resync_required while hidden
    visibility("hidden");
    es.emit("resync_required", { reason: "cursor_expired", server_epoch: "e2", seq: 2 });
    await vi.advanceTimersByTimeAsync(500);
    expect(reload).toHaveBeenCalledTimes(2);

    visibility("visible");
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(3);

    stop();
    hub.destroy();
  });

  it("enforces maxWaitMs so continuous high-frequency events cannot starve reloads", async () => {
    const hub = createRealtimeHub({
      eventSourceFactory: (url, init) => new MockEventSource(url, init) as unknown as EventSource,
    });
    const reload = vi.fn(async () => {});
    const stop = startRealtimeTopic(["task.changed"], reload, {
      hub,
      debounceMs: 100,
      maxWaitMs: 300,
      fallbackPollMs: 5000,
    });

    const es = MockEventSource.instances[0];
    es.emitOpen();
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(1);

    // Emit every 50ms (< debounceMs=100ms) for 350ms total
    for (let i = 0; i < 7; i += 1) {
      es.emit("task.changed", { type: "task.changed", seq: i });
      await vi.advanceTimersByTimeAsync(50);
    }
    // Must have flushed at least once when maxWaitMs (300ms) elapsed
    expect(reload.mock.calls.length).toBeGreaterThanOrEqual(2);

    // Trailing debounce after burst ends
    const beforeTail = reload.mock.calls.length;
    await vi.advanceTimersByTimeAsync(150);
    expect(reload.mock.calls.length).toBe(beforeTail + 1);

    stop();
    hub.destroy();
  });
});
