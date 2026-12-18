// @vitest-environment happy-dom
import { describe, expect, it, vi } from "vitest";
import {
  createStreamRevealScheduler,
  createTextDelta,
  createThinkingDelta,
  mergeChatStreamDeltaBatch,
} from "@/lib/stream-reveal-scheduler";

function createFrameQueue() {
  let nextId = 1;
  const frames = new Map<number, FrameRequestCallback>();
  return {
    requestFrame: vi.fn((cb: FrameRequestCallback) => {
      const id = nextId++;
      frames.set(id, cb);
      return id;
    }),
    cancelFrame: vi.fn((id: number) => {
      frames.delete(id);
    }),
    runNextFrame: () => {
      const entry = frames.entries().next();
      if (entry.done) return false;
      const [id, cb] = entry.value;
      frames.delete(id);
      cb(performance.now());
      return true;
    },
    pendingCount: () => frames.size,
  };
}

describe("createStreamRevealScheduler", () => {
  it("batches multiple streaming deltas into a single rAF commit", () => {
    const queue = createFrameQueue();
    const revealed: string[] = [];
    const scheduler = createStreamRevealScheduler<string>(
      (prev, next) => prev + next,
      (batch) => revealed.push(batch),
      {
        requestFrame: queue.requestFrame,
        cancelFrame: queue.cancelFrame,
        isInputPending: () => false,
      },
    );

    scheduler.push("Hello ");
    scheduler.push("world");
    scheduler.push("!");

    expect(revealed).toEqual([]);
    expect(scheduler.hasPending()).toBe(true);
    expect(queue.requestFrame).toHaveBeenCalledTimes(1);

    expect(queue.runNextFrame()).toBe(true);
    expect(revealed).toEqual(["Hello world!"]);
    expect(scheduler.hasPending()).toBe(false);
    expect(queue.pendingCount()).toBe(0);
  });

  it("yields animation frames when isInputPending reports active user input, then flushes once idle or capped", () => {
    const queue = createFrameQueue();
    const revealed: string[] = [];
    let inputPending = true;
    const scheduler = createStreamRevealScheduler<string>(
      (prev, next) => prev + next,
      (batch) => revealed.push(batch),
      {
        maxDeferredFrames: 2,
        requestFrame: queue.requestFrame,
        cancelFrame: queue.cancelFrame,
        isInputPending: () => inputPending,
      },
    );

    scheduler.push("A");
    // Frame 1: yields because input is pending
    queue.runNextFrame();
    expect(revealed).toEqual([]);
    expect(scheduler.hasPending()).toBe(true);

    // More deltas arrive while yielding
    scheduler.push("B");
    // Frame 2: yields again (2nd consecutive defer)
    queue.runNextFrame();
    expect(revealed).toEqual([]);

    // Frame 3: maxDeferredFrames (2) reached -> flushes to avoid starvation
    queue.runNextFrame();
    expect(revealed).toEqual(["AB"]);
    expect(scheduler.hasPending()).toBe(false);

    // Next batch yields once while input is pending, then flushes immediately when input clears
    scheduler.push("C");
    queue.runNextFrame();
    expect(revealed).toEqual(["AB"]);
    inputPending = false;
    queue.runNextFrame();
    expect(revealed).toEqual(["AB", "C"]);
  });

  it("flushes buffered deltas immediately on barrier events and cancels scheduled frames", () => {
    const queue = createFrameQueue();
    const revealed: string[] = [];
    const scheduler = createStreamRevealScheduler<string>(
      (prev, next) => prev + next,
      (batch) => revealed.push(batch),
      {
        requestFrame: queue.requestFrame,
        cancelFrame: queue.cancelFrame,
        isInputPending: () => true,
      },
    );

    scheduler.push("tok1");
    scheduler.push("tok2");
    expect(queue.pendingCount()).toBe(1);

    scheduler.flush();
    expect(revealed).toEqual(["tok1tok2"]);
    expect(queue.cancelFrame).toHaveBeenCalledTimes(1);
    expect(queue.pendingCount()).toBe(0);
    expect(scheduler.hasPending()).toBe(false);
  });

  it("discards pending deltas on cancel without invoking onReveal", () => {
    const queue = createFrameQueue();
    const revealed: string[] = [];
    const scheduler = createStreamRevealScheduler<string>(
      (prev, next) => prev + next,
      (batch) => revealed.push(batch),
      {
        requestFrame: queue.requestFrame,
        cancelFrame: queue.cancelFrame,
        isInputPending: () => false,
      },
    );

    scheduler.push("stale");
    scheduler.cancel();
    expect(queue.cancelFrame).toHaveBeenCalledTimes(1);
    expect(scheduler.hasPending()).toBe(false);
    expect(queue.runNextFrame()).toBe(false);
    expect(revealed).toEqual([]);
  });

  it("merges text deltas per message id and thinking deltas in ChatStreamDeltaBatch", () => {
    const b1 = createTextDelta("m1", "Hello ");
    const b2 = createThinkingDelta("step 1\n");
    const b3 = createTextDelta("m1", "world");
    const b4 = createTextDelta("m2", "steer");
    const b5 = createThinkingDelta("step 2");

    const merged = [b1, b2, b3, b4, b5].reduce(mergeChatStreamDeltaBatch);
    expect(merged.textByMessageId.get("m1")).toBe("Hello world");
    expect(merged.textByMessageId.get("m2")).toBe("steer");
    expect(merged.thinking).toBe("step 1\nstep 2");
  });
});
