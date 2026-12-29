import type { RoomMessage } from "@/lib/api";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
import * as session from "@/lib/session";

function sessionEnded(): boolean {
  try {
    return typeof session.isSessionEnded === "function" ? session.isSessionEnded() : false;
  } catch {
    return false;
  }
}

function onSessionEnd(cb: () => void): (() => void) | null {
  try {
    return typeof session.subscribeSessionEnded === "function" ? session.subscribeSessionEnded(cb) : null;
  } catch {
    return null;
  }
}

export const REALTIME_STREAM_URL = "/api/v1/events/stream";

export const REALTIME_TOPICS = [
  "live_worker.delta",
  "live_worker.state",
  "room.message",
  "task.changed",
  "gate.changed",
  "attention.changed",
  "schedule.changed",
  "memory.changed",
  "intent.changed",
  "ledger.changed",
  "project.changed",
  "desktop_approval.changed",
  "system.changed",
  "task.activity",
  "work_item.updated",
  "work_item.needs_you",
  "automation.run_updated",
  "contract_gate.blocked",
  "bot_mail.updated",
  "bot_room.message",
] as const;

export type RealtimeTopic = (typeof REALTIME_TOPICS)[number];

export type RealtimeConnectionState = "connecting" | "open" | "disconnected";

export type LiveWorkerDeltaKind =
  | "assistant"
  | "thinking"
  | "tool_start"
  | "tool_end"
  | "steer"
  | "done"
  | "error";

export interface LiveWorkerDeltaEvent {
  type: "live_worker.delta";
  task_id: string;
  dispatch_id: string;
  seat_key: string;
  kind: LiveWorkerDeltaKind;
  text: string;
  meta?: Record<string, unknown>;
  ts?: string;
}

export interface LiveWorkerStateEvent {
  type: "live_worker.state";
  task_id: string;
  dispatch_id: string;
  seat_key: string;
  state: string;
  review_enabled?: boolean;
  review_verdict?: string | null;
  worker?: LiveWorkerSummary;
  ts?: string;
}

export interface RoomMessageEvent {
  type: "room.message";
  task_id: string;
  message_id: string | number;
  sender: string;
  kind?: string;
  body?: string;
  message?: RoomMessage;
  ts?: string;
}

export interface ConnectedEvent {
  server_epoch: string;
  seq: number;
  event_id: string;
}

export interface ResyncRequiredEvent {
  reason: string;
  server_epoch: string;
  seq: number;
}

export type RealtimeEventHandler = (topic: string, data: Record<string, unknown>) => void;
export type RealtimeConnectionListener = (
  state: RealtimeConnectionState,
  prevState: RealtimeConnectionState,
) => void;
export type RealtimeResyncListener = (payload: ResyncRequiredEvent) => void;

export interface RealtimeHubOptions {
  endpoint?: string;
  graceDisconnectMs?: number;
  backoffMs?: readonly number[];
  eventSourceFactory?: (url: string, init: EventSourceInit) => EventSource;
}

const DEFAULT_BACKOFF_MS: readonly number[] = [1000, 2000, 4000, 8000, 15_000];
const DEFAULT_GRACE_DISCONNECT_MS = 1500;

function parseJsonObject(raw: unknown): Record<string, unknown> {
  if (typeof raw !== "string" || !raw.trim()) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
    return { value: parsed };
  } catch {
    return { raw };
  }
}

function defaultEventSourceFactory(url: string, init: EventSourceInit): EventSource | null {
  const Ctor = (globalThis as { EventSource?: typeof EventSource }).EventSource;
  if (typeof Ctor !== "function") return null;
  return new Ctor(url, init);
}

interface TopicSubscription {
  topics: Set<string>;
  handler: RealtimeEventHandler;
}

/**
 * Tab-level singleton EventSource multiplexer for `GET /api/v1/events/stream`.
 *
 * - Lazily connects on the first subscriber and disconnects after a short grace period when the
 *   last subscriber unsubscribes so route transitions do not churn the stream.
 * - Tracks `lastEventId`, exponential backoff reconnect (1s -> 2s -> 4s -> 8s -> 15s cap),
 *   and immediate reconnect on `visibilitychange` (visible) and `online`.
 * - Safely stays `disconnected` when `EventSource` is unavailable (e.g. non-browser test runners).
 */
export class RealtimeHub {
  private readonly endpoint: string;
  private readonly graceDisconnectMs: number;
  private readonly backoffMs: readonly number[];
  private readonly eventSourceFactory?: (url: string, init: EventSourceInit) => EventSource;

  private source: EventSource | null = null;
  private boundTopics = new Set<string>();
  private state: RealtimeConnectionState = "disconnected";
  private lastEventId: string | null = null;
  private backoffStep = 0;

  private reconnectTimer: ReturnType<typeof setTimeout> | undefined;
  private disconnectTimer: ReturnType<typeof setTimeout> | undefined;
  private envListenersAttached = false;
  private unsubSessionEnded: (() => void) | null = null;

  private readonly subscriptions = new Set<TopicSubscription>();
  private readonly connectionListeners = new Set<RealtimeConnectionListener>();
  private readonly resyncListeners = new Set<RealtimeResyncListener>();

  constructor(options: RealtimeHubOptions = {}) {
    this.endpoint = options.endpoint ?? REALTIME_STREAM_URL;
    this.graceDisconnectMs = options.graceDisconnectMs ?? DEFAULT_GRACE_DISCONNECT_MS;
    this.backoffMs = options.backoffMs && options.backoffMs.length > 0 ? options.backoffMs : DEFAULT_BACKOFF_MS;
    this.eventSourceFactory = options.eventSourceFactory;
  }

  getState(): RealtimeConnectionState {
    return this.state;
  }

  getLastEventId(): string | null {
    return this.lastEventId;
  }

  getSubscriberCount(): number {
    return this.subscriptions.size;
  }

  subscribe(topics: readonly string[], handler: RealtimeEventHandler): () => void {
    const normalized = topics.map((t) => t.trim()).filter(Boolean);
    const sub: TopicSubscription = { topics: new Set(normalized), handler };
    this.subscriptions.add(sub);
    this.clearDisconnectTimer();
    this.attachEnvListeners();

    if (this.source) {
      for (const topic of sub.topics) {
        if (topic !== "*") this.bindTopicListener(this.source, topic);
      }
    } else if (this.state === "disconnected" && !this.reconnectTimer) {
      this.connect();
    }

    return () => {
      if (!this.subscriptions.delete(sub)) return;
      if (this.subscriptions.size === 0) {
        this.scheduleGraceDisconnect();
      }
    };
  }

  onConnectionChange(cb: RealtimeConnectionListener): () => void {
    this.connectionListeners.add(cb);
    return () => {
      this.connectionListeners.delete(cb);
    };
  }

  onResync(cb: RealtimeResyncListener): () => void {
    this.resyncListeners.add(cb);
    return () => {
      this.resyncListeners.delete(cb);
    };
  }

  /** Force an immediate reconnect attempt if there are active subscribers and the stream is closed. */
  reconnectNow(): void {
    if (this.subscriptions.size === 0 || sessionEnded()) return;
    if (this.state === "open" || this.state === "connecting") return;
    this.clearReconnectTimer();
    this.backoffStep = 0;
    this.connect();
  }

  /** Close the underlying EventSource and clear all timers/listeners (primarily for tests). */
  destroy(): void {
    this.clearReconnectTimer();
    this.clearDisconnectTimer();
    this.closeSource();
    this.detachEnvListeners();
    this.subscriptions.clear();
    this.connectionListeners.clear();
    this.resyncListeners.clear();
    this.lastEventId = null;
    this.backoffStep = 0;
    this.state = "disconnected";
  }

  private setState(next: RealtimeConnectionState): void {
    if (this.state === next) return;
    const prev = this.state;
    this.state = next;
    for (const listener of [...this.connectionListeners]) {
      try {
        listener(next, prev);
      } catch {
        // Isolate subscriber errors.
      }
    }
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== undefined) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = undefined;
    }
  }

  private clearDisconnectTimer(): void {
    if (this.disconnectTimer !== undefined) {
      clearTimeout(this.disconnectTimer);
      this.disconnectTimer = undefined;
    }
  }

  private scheduleGraceDisconnect(): void {
    this.clearDisconnectTimer();
    if (this.graceDisconnectMs <= 0 || (!this.source && this.reconnectTimer === undefined)) {
      this.disconnectIdle();
      return;
    }
    this.disconnectTimer = setTimeout(() => {
      this.disconnectTimer = undefined;
      if (this.subscriptions.size === 0) {
        this.disconnectIdle();
      }
    }, this.graceDisconnectMs);
  }

  private disconnectIdle(): void {
    this.clearReconnectTimer();
    this.closeSource();
    this.detachEnvListeners();
    this.backoffStep = 0;
    this.setState("disconnected");
  }

  private closeSource(): void {
    const active = this.source;
    this.source = null;
    this.boundTopics.clear();
    if (active) {
      try {
        active.close();
      } catch {
        // Ignore close errors on already-closed streams.
      }
    }
  }

  private buildUrl(): string {
    if (!this.lastEventId) return this.endpoint;
    const sep = this.endpoint.includes("?") ? "&" : "?";
    return `${this.endpoint}${sep}last_event_id=${encodeURIComponent(this.lastEventId)}`;
  }

  private connect(): void {
    if (this.subscriptions.size === 0 || sessionEnded()) return;
    this.clearReconnectTimer();
    this.closeSource();

    const url = this.buildUrl();
    let es: EventSource | null = null;
    try {
      es = this.eventSourceFactory
        ? this.eventSourceFactory(url, { withCredentials: true })
        : defaultEventSourceFactory(url, { withCredentials: true });
    } catch {
      es = null;
    }

    if (!es) {
      this.setState("disconnected");
      return;
    }

    this.source = es;
    this.boundTopics.clear();
    this.setState("connecting");

    es.addEventListener("open", () => {
      if (this.source !== es) return;
      this.backoffStep = 0;
      this.setState("open");
    });

    es.addEventListener("connected", (ev: Event) => {
      if (this.source !== es) return;
      const msg = ev as MessageEvent;
      const data = parseJsonObject(msg.data);
      this.recordEventId(msg.lastEventId, data);
      this.backoffStep = 0;
      this.setState("open");
    });

    es.addEventListener("resync_required", (ev: Event) => {
      if (this.source !== es) return;
      const msg = ev as MessageEvent;
      const data = parseJsonObject(msg.data);
      // Clear any stale cursor before recording the resync payload's cursor so a
      // payload without a new event ID cannot leave an expired cursor behind.
      this.lastEventId = null;
      this.recordEventId(msg.lastEventId, data);
      const payload: ResyncRequiredEvent = {
        reason: typeof data.reason === "string" ? data.reason : "resync",
        server_epoch: typeof data.server_epoch === "string" ? data.server_epoch : "",
        seq: typeof data.seq === "number" ? data.seq : 0,
      };
      for (const listener of [...this.resyncListeners]) {
        try {
          listener(payload);
        } catch {
          // Isolate subscriber errors.
        }
      }
    });

    es.addEventListener("error", () => {
      if (this.source !== es) return;
      this.closeSource();
      this.setState("disconnected");
      this.scheduleReconnect();
    });

    for (const topic of REALTIME_TOPICS) {
      this.bindTopicListener(es, topic);
    }
    for (const sub of this.subscriptions) {
      for (const topic of sub.topics) {
        if (topic !== "*") this.bindTopicListener(es, topic);
      }
    }
  }

  private bindTopicListener(es: EventSource, topic: string): void {
    if (this.boundTopics.has(topic)) return;
    this.boundTopics.add(topic);
    es.addEventListener(topic, (ev: Event) => {
      if (this.source !== es) return;
      const msg = ev as MessageEvent;
      const data = parseJsonObject(msg.data);
      this.recordEventId(msg.lastEventId, data);
      this.dispatch(topic, data);
    });
  }

  private recordEventId(headerId: unknown, data: Record<string, unknown>): void {
    if (typeof headerId === "string" && headerId.length > 0) {
      this.lastEventId = headerId;
      return;
    }
    if (typeof data.event_id === "string" && data.event_id.length > 0) {
      this.lastEventId = data.event_id;
      return;
    }
    if (typeof data.server_epoch === "string" && typeof data.seq === "number") {
      this.lastEventId = `${data.server_epoch}:${data.seq}`;
    }
  }

  private dispatch(topic: string, data: Record<string, unknown>): void {
    for (const sub of [...this.subscriptions]) {
      if (!sub.topics.has(topic) && !sub.topics.has("*")) continue;
      try {
        sub.handler(topic, data);
      } catch {
        // Isolate subscriber errors so one component never blocks others.
      }
    }
  }

  private scheduleReconnect(): void {
    if (this.subscriptions.size === 0 || sessionEnded()) return;
    if (this.reconnectTimer !== undefined) return;
    const delay = this.backoffMs[Math.min(this.backoffStep, this.backoffMs.length - 1)];
    this.backoffStep = Math.min(this.backoffStep + 1, this.backoffMs.length - 1);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = undefined;
      if (this.subscriptions.size > 0 && !sessionEnded()) {
        this.connect();
      }
    }, delay);
  }

  private readonly handleVisibilityChange = (): void => {
    if (typeof document !== "undefined" && document.visibilityState === "visible") {
      this.reconnectNow();
    }
  };

  private readonly handleOnline = (): void => {
    this.reconnectNow();
  };

  private attachEnvListeners(): void {
    if (this.envListenersAttached) return;
    this.envListenersAttached = true;
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", this.handleVisibilityChange);
    }
    if (typeof window !== "undefined") {
      window.addEventListener("online", this.handleOnline);
    }
    this.unsubSessionEnded = onSessionEnd(() => {
      this.disconnectIdle();
    });
  }

  private detachEnvListeners(): void {
    if (!this.envListenersAttached) return;
    this.envListenersAttached = false;
    if (typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", this.handleVisibilityChange);
    }
    if (typeof window !== "undefined") {
      window.removeEventListener("online", this.handleOnline);
    }
    this.unsubSessionEnded?.();
    this.unsubSessionEnded = null;
  }
}

export function createRealtimeHub(options?: RealtimeHubOptions): RealtimeHub {
  return new RealtimeHub(options);
}

/** Shared tab-level singleton RealtimeHub used by all Looper realtime surfaces. */
export const realtimeHub = createRealtimeHub();
