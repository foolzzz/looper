export interface StreamRevealSchedulerOptions {
  /** Maximum consecutive frames yielded to pending user input before forcing a flush. */
  maxDeferredFrames?: number;
  /** Override requestAnimationFrame (defaults to globalThis.requestAnimationFrame / setTimeout fallback). */
  requestFrame?: (callback: FrameRequestCallback) => number;
  /** Override cancelAnimationFrame (defaults to globalThis.cancelAnimationFrame / clearTimeout fallback). */
  cancelFrame?: (handle: number) => void;
  /** Override input-pending probe (defaults to navigator.scheduling?.isInputPending). */
  isInputPending?: () => boolean;
}

export interface StreamRevealScheduler<T> {
  /** Buffer a streaming delta and schedule a single reveal on the next animation frame. */
  push(delta: T): void;
  /** Flush any buffered delta immediately (use on barrier events like done/final/tool/error). */
  flush(): void;
  /** Discard pending deltas and cancel any scheduled frame (use on cancel/unmount/switch). */
  cancel(): void;
  /** True when deltas are buffered awaiting reveal. */
  hasPending(): boolean;
}

interface NavigatorWithScheduling extends Navigator {
  scheduling?: {
    isInputPending?: (options?: { includeContinuous?: boolean }) => boolean;
  };
}

function defaultIsInputPending(): boolean {
  if (typeof navigator === "undefined") return false;
  const scheduling = (navigator as NavigatorWithScheduling).scheduling;
  if (!scheduling || typeof scheduling.isInputPending !== "function") return false;
  try {
    return Boolean(scheduling.isInputPending({ includeContinuous: true }));
  } catch {
    return false;
  }
}

function defaultRequestFrame(callback: FrameRequestCallback): number {
  if (typeof globalThis.requestAnimationFrame === "function") {
    return globalThis.requestAnimationFrame(callback);
  }
  return globalThis.setTimeout(() => callback(Date.now()), 16) as unknown as number;
}

function defaultCancelFrame(handle: number): void {
  if (typeof globalThis.cancelAnimationFrame === "function") {
    globalThis.cancelAnimationFrame(handle);
    return;
  }
  globalThis.clearTimeout(handle);
}

/**
 * Coalesces high-frequency streaming deltas into at most one UI commit per animation frame,
 * yielding to user typing/scrolling when `navigator.scheduling.isInputPending()` reports pending input.
 */
export function createStreamRevealScheduler<T>(
  merge: (previous: T, incoming: T) => T,
  onReveal: (batch: T) => void,
  options: StreamRevealSchedulerOptions = {},
): StreamRevealScheduler<T> {
  const maxDeferredFrames = options.maxDeferredFrames ?? 2;
  const requestFrame = options.requestFrame ?? defaultRequestFrame;
  const cancelFrame = options.cancelFrame ?? defaultCancelFrame;
  const isInputPending = options.isInputPending ?? defaultIsInputPending;

  let pending: { value: T } | null = null;
  let frameHandle: number | null = null;
  let deferredFrames = 0;

  const tick: FrameRequestCallback = () => {
    frameHandle = null;
    if (!pending) {
      deferredFrames = 0;
      return;
    }
    if (deferredFrames < maxDeferredFrames && isInputPending()) {
      deferredFrames += 1;
      frameHandle = requestFrame(tick);
      return;
    }
    const batch = pending.value;
    pending = null;
    deferredFrames = 0;
    onReveal(batch);
  };

  const schedule = () => {
    if (frameHandle !== null) return;
    frameHandle = requestFrame(tick);
  };

  return {
    push(delta: T) {
      pending = pending ? { value: merge(pending.value, delta) } : { value: delta };
      schedule();
    },
    flush() {
      if (frameHandle !== null) {
        cancelFrame(frameHandle);
        frameHandle = null;
      }
      deferredFrames = 0;
      if (!pending) return;
      const batch = pending.value;
      pending = null;
      onReveal(batch);
    },
    cancel() {
      if (frameHandle !== null) {
        cancelFrame(frameHandle);
        frameHandle = null;
      }
      pending = null;
      deferredFrames = 0;
    },
    hasPending() {
      return pending !== null;
    },
  };
}

export interface ChatStreamDeltaBatch {
  textByMessageId: Map<string, string>;
  thinking: string;
}

export function createTextDelta(messageId: string, chunk: string): ChatStreamDeltaBatch {
  const textByMessageId = new Map<string, string>();
  if (chunk) textByMessageId.set(messageId, chunk);
  return { textByMessageId, thinking: "" };
}

export function createThinkingDelta(chunk: string): ChatStreamDeltaBatch {
  return { textByMessageId: new Map(), thinking: chunk };
}

export function mergeChatStreamDeltaBatch(
  previous: ChatStreamDeltaBatch,
  incoming: ChatStreamDeltaBatch,
): ChatStreamDeltaBatch {
  const textByMessageId = new Map(previous.textByMessageId);
  for (const [id, chunk] of incoming.textByMessageId) {
    if (!chunk) continue;
    textByMessageId.set(id, (textByMessageId.get(id) ?? "") + chunk);
  }
  return {
    textByMessageId,
    thinking: previous.thinking + incoming.thinking,
  };
}
