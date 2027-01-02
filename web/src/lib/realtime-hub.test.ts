// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createRealtimeHub, REALTIME_STREAM_URL, type RealtimeConnectionState } from "@/lib/realtime-hub";
import { resetSessionGuard } from "@/lib/session";

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  readonly url: string;
  readonly init: EventSourceInit;
  closed = false;
  private listeners = new Map<string, Set<EventListener>>();

  constructor(url: string, init: EventSourceInit = {}) {
    this.url = url;
    this.init = init;
    FakeEventSource.instances.push(this);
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
    const ev = new Event("open");
    for (const cb of [...(this.listeners.get("open") ?? [])]) cb(ev);
  }

  emitError(): void {
    const ev = new Event("error");
    for (const cb of [...(this.listeners.get("error") ?? [])]) cb(ev);
  }

  emitEvent(type: string, data: unknown, lastEventId = ""): void {
    const ev = new MessageEvent(type, {
      data: typeof data === "string" ? data : JSON.stringify(data),
      lastEventId,
    });
    for (const cb of [...(this.listeners.get(type) ?? [])]) cb(ev);
  }
}

function setVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
  document.dispatchEvent(new Event("visibilitychange"));
}

describe("RealtimeHub", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    FakeEventSource.instances = [];
    resetSessionGuard();
    setVisibility("visible");
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("lazily opens ONE shared EventSource with credentials and disconnects after grace delay", async () => {
    const hub = createRealtimeHub({
      graceDisconnectMs: 500,
      eventSourceFactory: (url, init) => new FakeEventSource(url, init) as unknown as EventSource,
    });

    expect(FakeEventSource.instances).toHaveLength(0);
    expect(hub.getState()).toBe("disconnected");

    const states: RealtimeConnectionState[] = [];
    hub.onConnectionChange((next) => states.push(next));

    const receivedA: Array<{ topic: string; data: Record<string, unknown> }> = [];
    const receivedB: Array<{ topic: string; data: Record<string, unknown> }> = [];
    const unsubA = hub.subscribe(["task.changed"], (topic, data) => receivedA.push({ topic, data }));
    const unsubB = hub.subscribe(["gate.changed"], (topic, data) => receivedB.push({ topic, data }));

    expect(FakeEventSource.instances).toHaveLength(1);
    const es = FakeEventSource.instances[0];
    expect(es.url).toBe(REALTIME_STREAM_URL);
    expect(es.init).toEqual({ withCredentials: true });
    expect(hub.getState()).toBe("connecting");

    es.emitEvent("connected", { server_epoch: "ep1", seq: 10, event_id: "ep1:10" });
    expect(hub.getState()).toBe("open");
    // Connected handshake must not advance cursor before actual events are received.
    expect(hub.getLastEventId()).toBeNull();
    expect(states).toEqual(["connecting", "open"]);

    es.emitEvent("task.changed", { type: "task.changed", task_id: "t1" }, "ep1:11");
    es.emitEvent("gate.changed", { type: "gate.changed", task_id: "t1" }, "ep1:12");
    expect(receivedA).toEqual([{ topic: "task.changed", data: { type: "task.changed", task_id: "t1" } }]);
    expect(receivedB).toEqual([{ topic: "gate.changed", data: { type: "gate.changed", task_id: "t1" } }]);
    expect(hub.getLastEventId()).toBe("ep1:12");

    // Unsubscribing one keeps stream alive
    unsubA();
    await vi.advanceTimersByTimeAsync(1000);
    expect(es.closed).toBe(false);

    // Unsubscribing last waits for grace delay; re-subscribing during grace cancels disconnect
    unsubB();
    await vi.advanceTimersByTimeAsync(300);
    expect(es.closed).toBe(false);
    const unsubC = hub.subscribe(["task.changed"], () => {});
    await vi.advanceTimersByTimeAsync(500);
    expect(es.closed).toBe(false);
    expect(FakeEventSource.instances).toHaveLength(1);

    // Finally drop to zero past grace delay
    unsubC();
    await vi.advanceTimersByTimeAsync(500);
    expect(es.closed).toBe(true);
    expect(hub.getState()).toBe("disconnected");
    hub.destroy();
  });

  it("reconnects with exponential backoff (1s -> 2s -> 4s -> 8s -> 15s cap) and sends last_event_id", async () => {
    const hub = createRealtimeHub({
      eventSourceFactory: (url, init) => new FakeEventSource(url, init) as unknown as EventSource,
    });
    const unsub = hub.subscribe(["task.changed"], () => {});

    const es0 = FakeEventSource.instances[0];
    es0.emitEvent("connected", { server_epoch: "e1", seq: 5, event_id: "e1:5" });
    es0.emitEvent("task.changed", { type: "task.changed" }, "e1:6");
    expect(hub.getLastEventId()).toBe("e1:6");

    const expectedDelays = [1000, 2000, 4000, 8000, 15_000, 15_000];
    for (let i = 0; i < expectedDelays.length; i += 1) {
      const current = FakeEventSource.instances[FakeEventSource.instances.length - 1];
      current.emitError();
      expect(current.closed).toBe(true);
      expect(hub.getState()).toBe("disconnected");

      const delay = expectedDelays[i];
      const beforeCount = FakeEventSource.instances.length;
      await vi.advanceTimersByTimeAsync(delay - 1);
      expect(FakeEventSource.instances).toHaveLength(beforeCount);
      await vi.advanceTimersByTimeAsync(1);
      expect(FakeEventSource.instances).toHaveLength(beforeCount + 1);
      expect(FakeEventSource.instances[beforeCount].url).toBe(`${REALTIME_STREAM_URL}?last_event_id=e1%3A6`);
    }

    // Opening resets backoff back to 1s
    const latest = FakeEventSource.instances[FakeEventSource.instances.length - 1];
    latest.emitOpen();
    expect(hub.getState()).toBe("open");
    latest.emitError();
    const countBefore = FakeEventSource.instances.length;
    await vi.advanceTimersByTimeAsync(1000);
    expect(FakeEventSource.instances).toHaveLength(countBefore + 1);

    unsub();
    hub.destroy();
  });

  it("reconnects immediately on visibilitychange (visible) and online events", async () => {
    const hub = createRealtimeHub({
      eventSourceFactory: (url, init) => new FakeEventSource(url, init) as unknown as EventSource,
    });
    const unsub = hub.subscribe(["system.changed"], () => {});

    // Trigger error -> waiting on 1s backoff
    FakeEventSource.instances[0].emitError();
    expect(hub.getState()).toBe("disconnected");
    setVisibility("hidden");
    setVisibility("visible");
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(hub.getState()).toBe("connecting");

    // Error again -> waiting on backoff; online event triggers immediate reconnect
    FakeEventSource.instances[1].emitError();
    expect(hub.getState()).toBe("disconnected");
    window.dispatchEvent(new Event("online"));
    expect(FakeEventSource.instances).toHaveLength(3);
    expect(hub.getState()).toBe("connecting");

    unsub();
    hub.destroy();
  });

  it("dispatches resync_required events and stays disconnected gracefully if EventSource is unavailable", () => {
    const hub = createRealtimeHub({
      eventSourceFactory: (url, init) => new FakeEventSource(url, init) as unknown as EventSource,
    });
    const resyncs: Array<{ reason: string; server_epoch: string; seq: number }> = [];
    hub.onResync((payload) => resyncs.push(payload));
    const unsub = hub.subscribe(["task.changed"], () => {});
    FakeEventSource.instances[0].emitEvent("resync_required", {
      reason: "cursor_expired",
      server_epoch: "ep2",
      seq: 99,
    });
    expect(resyncs).toEqual([{ reason: "cursor_expired", server_epoch: "ep2", seq: 99 }]);
    expect(hub.getLastEventId()).toBe("ep2:99");

    // resync_required without a new cursor clears stale lastEventId instead of preserving it
    FakeEventSource.instances[0].emitEvent("resync_required", { reason: "epoch_reset" });
    expect(hub.getLastEventId()).toBeNull();

    unsub();
    hub.destroy();

    // Without EventSource global
    const fallbackHub = createRealtimeHub();
    const unsub2 = fallbackHub.subscribe(["task.changed"], () => {});
    expect(fallbackHub.getState()).toBe("disconnected");
    unsub2();
    fallbackHub.destroy();
  });

  it("persists lastEventId in sessionStorage across soft reload, handles server_draining, and dispatches worktree_diff.updated", async () => {
    window.sessionStorage.clear();
    const hub1 = createRealtimeHub({
      eventSourceFactory: (url, init) => new FakeEventSource(url, init) as unknown as EventSource,
    });
    const received: Array<{ topic: string; data: Record<string, unknown> }> = [];
    const unsub1 = hub1.subscribe(["worktree_diff.updated"], (topic, data) => received.push({ topic, data }));

    const es1 = FakeEventSource.instances[0];
    es1.emitEvent("connected", { server_epoch: "ep9", seq: 40, event_id: "ep9:40" });
    es1.emitEvent(
      "worktree_diff.updated",
      { type: "worktree_diff.updated", worktree_key: "wt_demo", action: "comments_injected", open_count: 0 },
      "ep9:41",
    );
    expect(received).toHaveLength(1);
    expect(received[0].data.worktree_key).toBe("wt_demo");
    expect(window.sessionStorage.getItem("looper.sse.lastEventId.v1")).toBe("ep9:41");

    // Simulate server_draining triggering fast reconnect after retry_ms
    const drains: Array<{ reason: string; retry_ms: number }> = [];
    hub1.onDraining((p) => drains.push(p));
    es1.emitEvent("server_draining", { reason: "restart", retry_ms: 1200 });
    expect(drains).toEqual([{ reason: "restart", retry_ms: 1200 }]);
    expect(es1.closed).toBe(true);
    await vi.advanceTimersByTimeAsync(1199);
    expect(FakeEventSource.instances).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(FakeEventSource.instances[1].url).toBe(`${REALTIME_STREAM_URL}?last_event_id=ep9%3A41`);

    unsub1();
    // Simulate soft reload: new hub restores persisted cursor without calling destroy() on hub1
    const hub2 = createRealtimeHub({
      eventSourceFactory: (url, init) => new FakeEventSource(url, init) as unknown as EventSource,
    });
    expect(hub2.getLastEventId()).toBe("ep9:41");
    const unsub2 = hub2.subscribe(["worktree_diff.updated"], () => {});
    expect(FakeEventSource.instances[2].url).toBe(`${REALTIME_STREAM_URL}?last_event_id=ep9%3A41`);

    unsub2();
    hub2.destroy();
    hub1.destroy();
    expect(window.sessionStorage.getItem("looper.sse.lastEventId.v1")).toBeNull();
  });

  it("preserves prior cursor if disconnected after connected handshake before replay arrives", async () => {
    const hub = createRealtimeHub({
      backoffMs: [500],
      eventSourceFactory: (url, init) => new FakeEventSource(url, init) as unknown as EventSource,
    });
    const unsub = hub.subscribe(["task.changed"], () => {});

    const es0 = FakeEventSource.instances[0];
    es0.emitEvent("task.changed", { type: "task.changed" }, "ep1:10");
    expect(hub.getLastEventId()).toBe("ep1:10");

    // Disconnect and reconnect
    es0.emitError();
    await vi.advanceTimersByTimeAsync(500);
    const es1 = FakeEventSource.instances[1];
    expect(es1.url).toBe(`${REALTIME_STREAM_URL}?last_event_id=ep1%3A10`);

    // Server sends connected with high-water mark ep1:15, then drops before sending 11..15
    es1.emitEvent("connected", { server_epoch: "ep1", seq: 15, event_id: "ep1:15" }, "ep1:15");
    expect(hub.getLastEventId()).toBe("ep1:10");
    es1.emitError();

    await vi.advanceTimersByTimeAsync(500);
    const es2 = FakeEventSource.instances[2];
    expect(es2.url).toBe(`${REALTIME_STREAM_URL}?last_event_id=ep1%3A10`);

    // Only once an actual replayed event arrives does the cursor advance
    es2.emitEvent("task.changed", { type: "task.changed" }, "ep1:11");
    expect(hub.getLastEventId()).toBe("ep1:11");

    unsub();
    hub.destroy();
  });
});
