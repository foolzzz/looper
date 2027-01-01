// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RealtimeReconnectBanner } from "@/components/realtime-reconnect-banner";
import { createRealtimeHub } from "@/lib/realtime-hub";
import { resetSessionGuard } from "@/lib/session";

class MockEventSource {
  static instances: MockEventSource[] = [];
  readonly url: string;
  closed = false;
  private listeners = new Map<string, Set<EventListener>>();

  constructor(url: string) {
    this.url = url;
    MockEventSource.instances.push(this);
  }
  addEventListener(type: string, cb: EventListener) {
    let set = this.listeners.get(type);
    if (!set) {
      set = new Set();
      this.listeners.set(type, set);
    }
    set.add(cb);
  }
  removeEventListener(type: string, cb: EventListener) {
    this.listeners.get(type)?.delete(cb);
  }
  close() {
    this.closed = true;
  }
  emit(type: string, data?: unknown) {
    const ev = data !== undefined
      ? new MessageEvent(type, { data: JSON.stringify(data) })
      : new Event(type);
    for (const cb of [...(this.listeners.get(type) ?? [])]) cb(ev);
  }
}

describe("RealtimeReconnectBanner", () => {
  let host: HTMLDivElement;

  beforeEach(() => {
    vi.useFakeTimers();
    MockEventSource.instances = [];
    resetSessionGuard();
    host = document.createElement("div");
    document.body.appendChild(host);
  });

  afterEach(() => {
    vi.useRealTimers();
    host.remove();
  });

  it("stays hidden during brief disconnects, shows after 1.5s, supports reconnect & dismiss, and hides when open", async () => {
    const hub = createRealtimeHub({
      persistCursor: false,
      backoffMs: [10_000],
      eventSourceFactory: (url) => new MockEventSource(url) as unknown as EventSource,
    });
    const unsub = hub.subscribe(["task.changed"], () => {});
    const root = createRoot(host);

    await act(async () => {
      root.render(<RealtimeReconnectBanner hub={hub} showDelayMs={1500} />);
    });

    // Open then disconnect
    act(() => {
      MockEventSource.instances[0].emit("open");
    });
    expect(host.querySelector("[data-realtime-reconnect-banner]")).toBeNull();

    act(() => {
      MockEventSource.instances[0].emit("error");
    });
    // Still hidden before 1.5s threshold
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(host.querySelector("[data-realtime-reconnect-banner]")).toBeNull();

    // Appears after 1.5s
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600);
    });
    expect(host.querySelector("[data-realtime-reconnect-banner]")).not.toBeNull();

    // Clicking reconnect triggers immediate reconnect
    const btn = host.querySelector<HTMLButtonElement>("[data-realtime-reconnect-now]");
    expect(btn).not.toBeNull();
    act(() => {
      btn!.click();
    });
    expect(MockEventSource.instances).toHaveLength(2);

    // Opening hides the banner again
    act(() => {
      MockEventSource.instances[1].emit("open");
    });
    expect(host.querySelector("[data-realtime-reconnect-banner]")).toBeNull();

    // Server draining shows banner immediately and can be dismissed
    act(() => {
      MockEventSource.instances[1].emit("server_draining", { reason: "restart", retry_ms: 1200 });
    });
    expect(host.querySelector("[data-realtime-reconnect-banner]")).not.toBeNull();
    const dismissBtn = host.querySelector<HTMLButtonElement>("[data-realtime-reconnect-dismiss]");
    act(() => {
      dismissBtn!.click();
    });
    expect(host.querySelector("[data-realtime-reconnect-banner]")).toBeNull();

    act(() => root.unmount());
    unsub();
    hub.destroy();
  });
});
