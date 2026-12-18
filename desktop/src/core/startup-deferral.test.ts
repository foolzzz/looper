import { describe, expect, it, vi } from "vitest";
import {
  BackgroundThrottlingLeaseManager,
  StartupDeferralQueue,
} from "./startup-deferral";

describe("StartupDeferralQueue", () => {
  it("defers enqueued tasks until markReady() and chains them via setImmediate turns", async () => {
    const scheduled: Array<() => void> = [];
    const order: string[] = [];
    const queue = new StartupDeferralQueue({
      scheduleImmediate: (cb) => {
        scheduled.push(cb);
      },
    });

    queue.enqueue("tray", () => {
      order.push("tray");
    });
    queue.enqueue("updates", async () => {
      order.push("updates");
    });
    queue.enqueue("popouts", () => {
      order.push("popouts");
    });

    expect(queue.isReady()).toBe(false);
    expect(queue.pendingCount()).toBe(3);
    expect(order).toEqual([]);
    expect(scheduled).toHaveLength(0);

    // Firing ready-to-show schedules only the first deferred task on the next tick.
    queue.markReady();
    expect(queue.isReady()).toBe(true);
    expect(scheduled).toHaveLength(1);
    expect(order).toEqual([]);

    // Drain each chained setImmediate tick one by one.
    const drained = queue.whenDrained();
    while (scheduled.length > 0) {
      const next = scheduled.shift()!;
      next();
      for (let i = 0; i < 6; i += 1) {
        await Promise.resolve();
      }
    }
    await drained;

    expect(order).toEqual(["tray", "updates", "popouts"]);
    expect(queue.pendingCount()).toBe(0);
  });

  it("isolates task errors and supports late enqueues after ready", async () => {
    const errors: string[] = [];
    const order: string[] = [];
    const queue = new StartupDeferralQueue({
      onError: (label) => errors.push(label),
    });

    queue.enqueue("boom", () => {
      throw new Error("boom");
    });
    queue.enqueue("after-boom", () => {
      order.push("after-boom");
    });

    queue.markReady();
    await queue.whenDrained();

    expect(errors).toEqual(["boom"]);
    expect(order).toEqual(["after-boom"]);

    queue.enqueue("late-task", () => {
      order.push("late-task");
    });
    await queue.whenDrained();
    expect(order).toEqual(["after-boom", "late-task"]);
  });

  it("cancels queued tasks cleanly on dispose()", async () => {
    const ran = vi.fn();
    const queue = new StartupDeferralQueue();
    queue.enqueue("never-run", ran);
    queue.dispose();
    queue.markReady();
    await queue.whenDrained();
    expect(ran).not.toHaveBeenCalled();
  });
});

describe("BackgroundThrottlingLeaseManager", () => {
  it("throttles hidden windows unless an active streaming lease is held", () => {
    const setBackgroundThrottling = vi.fn();
    const manager = new BackgroundThrottlingLeaseManager();

    // Visible on register -> background throttling disabled (false).
    manager.register("main-workspace", { setBackgroundThrottling }, true);
    expect(setBackgroundThrottling).toHaveBeenLastCalledWith(false);
    expect(manager.isThrottled("main-workspace")).toBe(false);

    // Hidden with no lease -> background throttling enabled (true).
    manager.setVisible("main-workspace", false);
    expect(setBackgroundThrottling).toHaveBeenLastCalledWith(true);
    expect(manager.isThrottled("main-workspace")).toBe(true);

    // Acquiring streaming lease while hidden -> unthrottled (false).
    const release = manager.acquireLease("main-workspace", "sse-stream");
    expect(setBackgroundThrottling).toHaveBeenLastCalledWith(false);
    expect(manager.isThrottled("main-workspace")).toBe(false);

    // Releasing lease while still hidden -> throttled again (true).
    release();
    expect(setBackgroundThrottling).toHaveBeenLastCalledWith(true);
    expect(manager.isThrottled("main-workspace")).toBe(true);

    // Showing window -> unthrottled (false).
    manager.setVisible("main-workspace", true);
    expect(setBackgroundThrottling).toHaveBeenLastCalledWith(false);
    expect(manager.isThrottled("main-workspace")).toBe(false);
  });
});
