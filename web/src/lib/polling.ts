import { useEffect, useRef } from "react";
import { realtimeHub, type RealtimeHub } from "@/lib/realtime-hub";

/** Polls politely: `tick` runs at once, and again `intervalMs` after the previous one settled (never two at a time).
 * It waits while the tab is hidden and runs again as soon as the tab is visible. `tick` resolving true ends the
 * polling; the returned function ends it too and aborts the `tick` in flight (its `signal`). */
export function startPolling(
  tick: (signal: AbortSignal) => Promise<boolean | void>,
  intervalMs: number,
): () => void {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let inFlight = false;
  let stopped = false;

  const stop = () => {
    stopped = true;
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", onVisibility);
    controller.abort();
  };

  const run = async () => {
    clearTimeout(timer);
    if (stopped || inFlight || document.visibilityState === "hidden") return;
    inFlight = true;
    let done = false;
    try {
      done = (await tick(controller.signal)) === true;
    } catch {
      // The tick reports its own errors; a failed one is tried again.
    }
    inFlight = false;
    if (stopped) return;
    if (done) stop();
    else timer = setTimeout(run, intervalMs);
  };

  function onVisibility() {
    if (document.visibilityState === "visible") void run();
  }

  document.addEventListener("visibilitychange", onVisibility);
  void run();
  return stop;
}

export interface RealtimeTopicOptions {
  /** Debounce delay in ms for coalescing bursts of topic/resync events (default 80ms). */
  debounceMs?: number;
  /** Maximum delay in ms before a continuous event burst must flush a reload (default max(debounceMs * 5, 500)). */
  maxWaitMs?: number;
  /** Fallback poll interval in ms used ONLY when RealtimeHub is not open (default 15_000ms; 0 disables fallback polling). */
  fallbackPollMs?: number;
  /** When false, subscribes nothing and runs no reload or fallback timer (default true). */
  enabled?: boolean;
  /** Optional RealtimeHub instance (defaults to singleton `realtimeHub`). */
  hub?: RealtimeHub;
  /** Optional event payload filter; return false to ignore irrelevant events (e.g. other task_id). */
  filter?: (topic: string, data: Record<string, unknown>) => boolean;
  /** Whether to run `reload` immediately upon subscribing (default true). */
  immediate?: boolean;
}

export interface UseRealtimeTopicOptions extends RealtimeTopicOptions {
  /** Optional dependency list that restarts the subscription & initial load when values change. */
  deps?: readonly unknown[];
}

/**
 * Event-driven replacement for `startPolling`:
 * - Subscribes to `topics` on the shared `RealtimeHub`.
 * - While `hub.getState() === "open"`, ZERO periodic polling timers run.
 * - Triggers debounced `reload(signal)` ONLY on matching topic events, `resync_required`,
 *   or transitions back to `"open"` after a disconnect.
 * - Starts a polite fallback timer (`fallbackPollMs`) ONLY while `hub.getState() !== "open"`,
 *   and immediately clears it the instant the SSE stream opens.
 * - Returning `true` from `reload` stops both fallback polling and future event reloads.
 */
export function startRealtimeTopic(
  topics: readonly string[],
  reload: (signal: AbortSignal) => void | boolean | Promise<void | boolean>,
  opts: RealtimeTopicOptions = {},
): () => void {
  const {
    debounceMs = 80,
    maxWaitMs,
    fallbackPollMs = 15_000,
    enabled = true,
    hub = realtimeHub,
    filter,
    immediate = true,
  } = opts;

  if (!enabled) return () => {};

  const effectiveMaxWaitMs = debounceMs > 0
    ? Math.max(debounceMs, maxWaitMs ?? Math.max(debounceMs * 5, 500))
    : 0;

  const controller = new AbortController();
  let debounceTimer: ReturnType<typeof setTimeout> | undefined;
  let maxWaitTimer: ReturnType<typeof setTimeout> | undefined;
  let fallbackTimer: ReturnType<typeof setTimeout> | undefined;
  let inFlight = false;
  let dirty = false;
  let pendingWhileHidden = false;
  let stopped = false;
  let done = false;
  let hasRun = false;

  const clearDebounce = () => {
    if (debounceTimer !== undefined) {
      clearTimeout(debounceTimer);
      debounceTimer = undefined;
    }
    if (maxWaitTimer !== undefined) {
      clearTimeout(maxWaitTimer);
      maxWaitTimer = undefined;
    }
  };

  const clearFallback = () => {
    if (fallbackTimer !== undefined) {
      clearTimeout(fallbackTimer);
      fallbackTimer = undefined;
    }
  };

  const isHidden = () =>
    typeof document !== "undefined" && document.visibilityState === "hidden";

  const scheduleFallback = () => {
    clearFallback();
    if (
      stopped
      || done
      || inFlight
      || fallbackPollMs <= 0
      || hub.getState() === "open"
      || isHidden()
    ) {
      return;
    }
    fallbackTimer = setTimeout(() => {
      fallbackTimer = undefined;
      void run();
    }, fallbackPollMs);
  };

  const scheduleDebounced = () => {
    if (stopped || done) return;
    if (isHidden()) {
      pendingWhileHidden = true;
      clearDebounce();
      return;
    }
    if (debounceMs <= 0) {
      clearDebounce();
      void run();
      return;
    }
    if (debounceTimer !== undefined) {
      clearTimeout(debounceTimer);
      debounceTimer = undefined;
    }
    debounceTimer = setTimeout(() => {
      debounceTimer = undefined;
      void run();
    }, debounceMs);
    if (maxWaitTimer === undefined && effectiveMaxWaitMs > 0) {
      maxWaitTimer = setTimeout(() => {
        maxWaitTimer = undefined;
        void run();
      }, effectiveMaxWaitMs);
    }
  };

  const run = async () => {
    clearDebounce();
    clearFallback();
    if (stopped || done) return;
    if (isHidden()) {
      pendingWhileHidden = true;
      return;
    }
    if (inFlight) {
      dirty = true;
      return;
    }
    inFlight = true;
    dirty = false;
    pendingWhileHidden = false;
    hasRun = true;
    try {
      const finished = await reload(controller.signal);
      if (finished === true) done = true;
    } catch {
      // Callers report their own errors.
    }
    inFlight = false;
    if (stopped) return;
    if (done) {
      stop();
      return;
    }
    if (dirty) {
      dirty = false;
      scheduleDebounced();
    } else if (hub.getState() !== "open") {
      scheduleFallback();
    }
  };

  const unsubTopic = hub.subscribe(topics, (topic, data) => {
    if (stopped || done) return;
    if (filter && !filter(topic, data)) return;
    scheduleDebounced();
  });

  // Check state AFTER subscribe() so an initial cold-start transition ("disconnected" -> "connecting")
  // is not misclassified as a mid-session disconnect that would duplicate the immediate initial load.
  let sawDisconnect = hub.getState() === "disconnected";

  const unsubResync = hub.onResync(() => {
    if (stopped || done) return;
    scheduleDebounced();
  });

  const unsubConn = hub.onConnectionChange((nextState, prevState) => {
    if (stopped || done) return;
    if (nextState === "open") {
      clearFallback();
      if (sawDisconnect || prevState === "disconnected") {
        sawDisconnect = false;
        scheduleDebounced();
      }
      return;
    }
    if (nextState === "disconnected") {
      sawDisconnect = true;
    }
    if (!inFlight && fallbackTimer === undefined) {
      scheduleFallback();
    }
  });

  const onVisibility = () => {
    if (stopped || done) return;
    if (isHidden()) {
      clearFallback();
    } else if (pendingWhileHidden || (!hasRun && immediate) || hub.getState() !== "open") {
      pendingWhileHidden = false;
      void run();
    }
  };

  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", onVisibility);
  }

  const stop = () => {
    if (stopped) return;
    stopped = true;
    clearDebounce();
    clearFallback();
    unsubTopic();
    unsubResync();
    unsubConn();
    if (typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", onVisibility);
    }
    controller.abort();
  };

  if (immediate) {
    void run();
  } else if (hub.getState() !== "open") {
    scheduleFallback();
  }

  return stop;
}

/**
 * React hook wrapping `startRealtimeTopic`.
 * Keeps `reload` and `filter` in refs so inline callbacks never churn subscriptions,
 * while stabilizing `topics` by value and optionally restarting on `opts.deps`.
 */
export function useRealtimeTopic(
  topics: readonly string[],
  reload: (signal: AbortSignal) => void | boolean | Promise<void | boolean>,
  opts: UseRealtimeTopicOptions = {},
): void {
  const {
    debounceMs = 80,
    maxWaitMs,
    fallbackPollMs = 15_000,
    enabled = true,
    hub = realtimeHub,
    filter,
    immediate = true,
    deps = [],
  } = opts;

  const reloadRef = useRef(reload);
  reloadRef.current = reload;
  const filterRef = useRef(filter);
  filterRef.current = filter;

  const topicsKey = topics.join("\0");

  useEffect(() => {
    if (!enabled) return;
    const topicList = topicsKey ? topicsKey.split("\0") : [];
    return startRealtimeTopic(
      topicList,
      (signal) => reloadRef.current(signal),
      {
        debounceMs,
        maxWaitMs,
        fallbackPollMs,
        enabled,
        hub,
        immediate,
        filter: filterRef.current
          ? (topic, data) => (filterRef.current ? filterRef.current(topic, data) : true)
          : undefined,
      },
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [topicsKey, debounceMs, maxWaitMs, fallbackPollMs, enabled, hub, immediate, ...deps]);
}
