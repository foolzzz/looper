import http from "node:http";
import https from "node:https";
import type { PeerCertificate, TLSSocket } from "node:tls";
import { computeDerSha256Hex, normalizeCertFingerprint } from "../core/tls-pinning";

export const SSE_BACKOFF_SCHEDULE_MS = [1_000, 2_000, 4_000, 8_000, 15_000] as const;

export const TRAY_REFRESH_TOPICS = new Set<string>([
  "attention.changed",
  "gate.changed",
  "task.changed",
  "desktop_approval.changed",
  "system.changed",
  "resync_required",
  "activity",
  "work_item.updated",
  "work_item.needs_you",
  "automation.run_updated",
  "contract_gate.blocked",
  "bot_mail.updated",
  "bot_room.message",
  "dashboard.task_board.updated",
]);

export const RENDERER_FORWARD_TOPICS = new Set<string>([
  "live_worker.delta",
  "live_worker.state",
  "room.message",
  "resync_required",
  "server_draining",
  "work_item.updated",
  "work_item.needs_you",
  "automation.run_updated",
  "contract_gate.blocked",
  "bot_mail.updated",
  "bot_room.message",
  "worktree_diff.updated",
  "dashboard.task_board.updated",
]);

export const FLEET_PULSE_TOPICS = new Set<string>([
  "live_worker.state",
  "live_worker.delta",
  "gate.changed",
  "task.changed",
  "resync_required",
  "work_item.updated",
  "work_item.needs_you",
  "contract_gate.blocked",
  "worktree_diff.updated",
  "dashboard.task_board.updated",
]);

export interface WorkItemUpdatedEventPayload {
  itemId: string;
  status: string;
  version: number;
  managerId: string;
  title: string;
  needsYouCount: number;
}

export interface WorkItemNeedsYouEventPayload {
  itemId: string;
  title: string;
  managerId: string;
  asksCount: number;
  needsYouSince: string | null;
}

export interface AutomationRunUpdatedEventPayload {
  automationId: string;
  runId: string;
  status: string;
  subjectKey: string;
  foldedCount: number;
}

export interface ContractGateBlockedEventPayload {
  packageId: string;
  repo: string;
  gateDecision: string;
  gateReasons: string[];
  workItemId: string | null;
}

export interface BotMailUpdatedEventPayload {
  threadId: string;
  messageId: string;
  kind: string;
  status: string;
  fromBotId: string;
  toBotId: string;
  workItemId: string | null;
  wakesTarget: boolean;
  wakeSuppressedReason: string | null;
  updatedAt: string | null;
}

export interface BotRoomMessageEventPayload {
  roomId: string;
  messageId: string;
  senderKind: string;
  senderId: string;
  mentions: string[];
  wokenBots: string[];
  suppressedBots: string[];
  wakeSuppressedReason: string | null;
  autoRoundCount: number;
  createdAt: string | null;
}

export interface WorktreeDiffUpdatedEventPayload {
  worktreeKey: string;
  action: string;
  commentIds: string[];
  injectedRunId: string | null;
  openCount: number;
  ts: string | null;
}

export interface DashboardTaskBoardUpdatedEventPayload {
  taskId: string;
  prevColumn: string | null;
  nextColumn: string | null;
  needsYouCount: number;
  activeWorkerCount: number;
  ts: string | null;
}

export interface ServerDrainingEventPayload {
  reason: string;
  retryMs: number;
}

export interface SseFrame {
  id: string | null;
  event: string;
  data: string;
  retryMs: number | null;
}

export interface DesktopRealtimeEvent {
  type: string;
  event: string;
  id: string | null;
  data: Record<string, unknown>;
}

export interface SseTargetAuth {
  baseUrl: string;
  bearerToken?: string | null;
  cookieHeader?: string | null;
  pinnedSha256?: string | null;
  topics?: string[];
}

export function computeSseBackoffMs(
  attempt: number,
  schedule: readonly number[] = SSE_BACKOFF_SCHEDULE_MS,
): number {
  if (schedule.length === 0) return 1_000;
  const idx = Math.max(0, Math.min(Math.floor(attempt) - 1, schedule.length - 1));
  return schedule[idx];
}

/**
 * Incremental RFC 8895 / WHATWG EventSource parser operating on raw UTF-8 byte
 * buffers so multi-byte characters split across TCP chunks never corrupt.
 */
export class SseFrameParser {
  private lineChunks: Buffer[] = [];
  private trailingCR = false;
  private currentEvent: string | null = null;
  private currentDataLines: string[] = [];
  private currentId: string | null = null;
  private currentRetryMs: number | null = null;
  private hasIdField = false;
  public lastEventId: string | null;

  constructor(initialLastEventId: string | null = null) {
    this.lastEventId = initialLastEventId;
  }

  feed(input: Buffer | string): SseFrame[] {
    const buf = typeof input === "string" ? Buffer.from(input, "utf8") : input;
    if (buf.length === 0) return [];

    const frames: SseFrame[] = [];
    let index = 0;

    if (this.trailingCR) {
      this.trailingCR = false;
      if (buf[0] === 0x0a) {
        index = 1;
      }
    }

    let segStart = index;
    while (index < buf.length) {
      const byte = buf[index];
      if (byte === 0x0d || byte === 0x0a) {
        if (segStart < index) {
          this.lineChunks.push(buf.subarray(segStart, index));
        }
        index += 1;
        if (byte === 0x0d) {
          if (index < buf.length && buf[index] === 0x0a) {
            index += 1;
          } else if (index === buf.length) {
            this.trailingCR = true;
          }
        }
        const line =
          this.lineChunks.length === 0
            ? ""
            : Buffer.concat(this.lineChunks).toString("utf8");
        this.lineChunks = [];
        const emitted = this.processLine(line);
        if (emitted) {
          frames.push(emitted);
        }
        segStart = index;
      } else {
        index += 1;
      }
    }

    if (segStart < buf.length) {
      this.lineChunks.push(Buffer.from(buf.subarray(segStart)));
    }
    return frames;
  }

  finish(): SseFrame[] {
    // Per the SSE spec, an event is only dispatched on a terminating blank line.
    // Discard any incomplete trailing bytes/frame on EOF so truncated frames
    // never emit or advance `lastEventId`.
    this.trailingCR = false;
    this.lineChunks = [];
    this.currentEvent = null;
    this.currentDataLines = [];
    this.currentId = null;
    this.currentRetryMs = null;
    this.hasIdField = false;
    return [];
  }

  private processLine(line: string): SseFrame | null {
    if (line.length === 0) {
      return this.dispatchCurrentFrame();
    }
    // Comments / keepalive pings (e.g. ": ping")
    if (line.startsWith(":")) {
      return null;
    }

    let field: string;
    let value: string;
    const colonIdx = line.indexOf(":");
    if (colonIdx >= 0) {
      field = line.slice(0, colonIdx);
      value = line.slice(colonIdx + 1);
      if (value.startsWith(" ")) {
        value = value.slice(1);
      }
    } else {
      field = line;
      value = "";
    }

    switch (field) {
      case "event":
        this.currentEvent = value;
        break;
      case "data":
        this.currentDataLines.push(value);
        break;
      case "id":
        if (!value.includes("\0")) {
          this.currentId = value;
          this.hasIdField = true;
        }
        break;
      case "retry":
        if (/^\d+$/.test(value)) {
          this.currentRetryMs = Number.parseInt(value, 10);
        }
        break;
      default:
        break;
    }
    return null;
  }

  private dispatchCurrentFrame(): SseFrame | null {
    const eventName = this.currentEvent && this.currentEvent.length > 0 ? this.currentEvent : "message";
    const dataLines = this.currentDataLines;
    const frameId = this.hasIdField ? this.currentId : this.lastEventId;
    const retryMs = this.currentRetryMs;

    if (this.hasIdField) {
      this.lastEventId = this.currentId;
    }

    this.currentEvent = null;
    this.currentDataLines = [];
    this.currentId = null;
    this.currentRetryMs = null;
    this.hasIdField = false;

    if (dataLines.length === 0) {
      return null;
    }

    return {
      id: frameId,
      event: eventName,
      data: dataLines.join("\n"),
      retryMs,
    };
  }
}

export function parseRealtimeEvent(frame: SseFrame): DesktopRealtimeEvent {
  let parsed: Record<string, unknown> = {};
  if (frame.data.trim().length > 0) {
    try {
      const candidate = JSON.parse(frame.data) as unknown;
      if (candidate && typeof candidate === "object" && !Array.isArray(candidate)) {
        parsed = candidate as Record<string, unknown>;
      } else {
        parsed = { value: candidate };
      }
    } catch {
      parsed = { raw: frame.data };
    }
  }
  const jsonType = typeof parsed.type === "string" && parsed.type.trim() ? parsed.type.trim() : null;
  const resolvedType =
    frame.event && frame.event !== "message" ? frame.event : jsonType || frame.event || "message";
  return {
    type: resolvedType,
    event: frame.event || resolvedType,
    id: frame.id,
    data: parsed,
  };
}

export function shouldRefreshTrayForEvent(eventType: string): boolean {
  return TRAY_REFRESH_TOPICS.has(eventType);
}

export function shouldForwardEventToRenderers(eventType: string): boolean {
  return RENDERER_FORWARD_TOPICS.has(eventType);
}

export function isFleetPulseTopic(eventType: string): boolean {
  return FLEET_PULSE_TOPICS.has(eventType);
}

function readEventString(data: Record<string, unknown>, key: string): string {
  const val = data[key];
  return typeof val === "string" ? val.trim() : "";
}

function readEventInt(data: Record<string, unknown>, key: string, fallback = 0): number {
  const val = data[key];
  return typeof val === "number" && Number.isFinite(val) ? Math.floor(val) : fallback;
}

export function parseWorkItemUpdatedEvent(
  event: DesktopRealtimeEvent,
): WorkItemUpdatedEventPayload | null {
  if (event.type !== "work_item.updated") return null;
  const itemId = readEventString(event.data, "item_id");
  if (!itemId) return null;
  return {
    itemId,
    status: readEventString(event.data, "status") || "planned",
    version: Math.max(1, readEventInt(event.data, "version", 1)),
    managerId: readEventString(event.data, "manager_id") || "manager",
    title: readEventString(event.data, "title") || itemId,
    needsYouCount: Math.max(0, readEventInt(event.data, "needs_you_count", 0)),
  };
}

export function parseWorkItemNeedsYouEvent(
  event: DesktopRealtimeEvent,
): WorkItemNeedsYouEventPayload | null {
  if (event.type !== "work_item.needs_you") return null;
  const itemId = readEventString(event.data, "item_id");
  if (!itemId) return null;
  const since = readEventString(event.data, "needs_you_since");
  return {
    itemId,
    title: readEventString(event.data, "title") || itemId,
    managerId: readEventString(event.data, "manager_id") || "manager",
    asksCount: Math.max(0, readEventInt(event.data, "asks_count", 0)),
    needsYouSince: since || null,
  };
}

export function parseAutomationRunUpdatedEvent(
  event: DesktopRealtimeEvent,
): AutomationRunUpdatedEventPayload | null {
  if (event.type !== "automation.run_updated") return null;
  const automationId = readEventString(event.data, "automation_id");
  const runId = readEventString(event.data, "run_id");
  if (!automationId || !runId) return null;
  return {
    automationId,
    runId,
    status: readEventString(event.data, "status") || "running",
    subjectKey: readEventString(event.data, "subject_key"),
    foldedCount: Math.max(0, readEventInt(event.data, "folded_count", 0)),
  };
}

export function parseContractGateBlockedEvent(
  event: DesktopRealtimeEvent,
): ContractGateBlockedEventPayload | null {
  if (event.type !== "contract_gate.blocked") return null;
  const packageId = readEventString(event.data, "package_id");
  const repo = readEventString(event.data, "repo");
  if (!packageId && !repo) return null;
  const rawReasons = Array.isArray(event.data.gate_reasons) ? event.data.gate_reasons : [];
  const gateReasons = rawReasons.filter(
    (r): r is string => typeof r === "string" && r.trim().length > 0,
  );
  const workItemId = readEventString(event.data, "work_item_id") || null;
  return {
    packageId: packageId || repo,
    repo: repo || "repository",
    gateDecision: readEventString(event.data, "gate_decision") || "blocked",
    gateReasons,
    workItemId,
  };
}

function readEventStringArray(data: Record<string, unknown>, key: string): string[] {
  const raw = data[key];
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((item): item is string => typeof item === "string" && item.trim().length > 0)
    .map((item) => item.trim());
}

export function parseBotMailUpdatedEvent(
  event: DesktopRealtimeEvent,
): BotMailUpdatedEventPayload | null {
  if (event.type !== "bot_mail.updated") return null;
  const threadId = readEventString(event.data, "thread_id");
  if (!threadId) return null;
  return {
    threadId,
    messageId: readEventString(event.data, "message_id"),
    kind: readEventString(event.data, "kind") || "question",
    status: readEventString(event.data, "status") || "open",
    fromBotId: readEventString(event.data, "from_bot_id"),
    toBotId: readEventString(event.data, "to_bot_id"),
    workItemId: readEventString(event.data, "work_item_id") || null,
    wakesTarget: event.data.wakes_target === true,
    wakeSuppressedReason: readEventString(event.data, "wake_suppressed_reason") || null,
    updatedAt: readEventString(event.data, "updated_at") || null,
  };
}

export function parseBotRoomMessageEvent(
  event: DesktopRealtimeEvent,
): BotRoomMessageEventPayload | null {
  if (event.type !== "bot_room.message") return null;
  const roomId = readEventString(event.data, "room_id");
  if (!roomId) return null;
  return {
    roomId,
    messageId: readEventString(event.data, "message_id"),
    senderKind: readEventString(event.data, "sender_kind") || "bot",
    senderId: readEventString(event.data, "sender_id"),
    mentions: readEventStringArray(event.data, "mentions"),
    wokenBots: readEventStringArray(event.data, "woken_bots"),
    suppressedBots: readEventStringArray(event.data, "suppressed_bots"),
    wakeSuppressedReason: readEventString(event.data, "wake_suppressed_reason") || null,
    autoRoundCount: Math.max(0, readEventInt(event.data, "auto_round_count", 0)),
    createdAt: readEventString(event.data, "created_at") || null,
  };
}

/**
 * Returns true only for operator-relevant Bot Mail escalations (circuit-broken
 * threads or hop-limit suppression), preventing notification spam on routine
 * bot-to-bot question/reply traffic.
 */
export function isBotMailOperatorEscalation(payload: BotMailUpdatedEventPayload): boolean {
  return (
    payload.status === "circuit_broken" ||
    payload.wakeSuppressedReason === "hop_limit_reached"
  );
}

/**
 * Returns true only when a Bot Group Room hits its automatic convergence round
 * limit and requests operator intervention.
 */
export function isBotRoomOperatorEscalation(payload: BotRoomMessageEventPayload): boolean {
  return payload.wakeSuppressedReason === "auto_round_limit";
}

export const MIN_DRAIN_RETRY_MS = 500;
export const MAX_DRAIN_RETRY_MS = 5_000;
export const DEFAULT_DRAIN_RETRY_MS = 1_500;

export function clampDrainRetryMs(raw: unknown): number {
  const num =
    typeof raw === "number" && Number.isFinite(raw)
      ? Math.floor(raw)
      : DEFAULT_DRAIN_RETRY_MS;
  return Math.max(MIN_DRAIN_RETRY_MS, Math.min(MAX_DRAIN_RETRY_MS, num));
}

export function parseWorktreeDiffUpdatedEvent(
  event: DesktopRealtimeEvent,
): WorktreeDiffUpdatedEventPayload | null {
  if (event.type !== "worktree_diff.updated") return null;
  const worktreeKey = readEventString(event.data, "worktree_key");
  if (!worktreeKey) return null;
  return {
    worktreeKey,
    action: readEventString(event.data, "action") || "updated",
    commentIds: readEventStringArray(event.data, "comment_ids"),
    injectedRunId: readEventString(event.data, "injected_run_id") || null,
    openCount: Math.max(0, readEventInt(event.data, "open_count", 0)),
    ts: readEventString(event.data, "ts") || null,
  };
}

export function parseDashboardTaskBoardUpdatedEvent(
  event: DesktopRealtimeEvent,
): DashboardTaskBoardUpdatedEventPayload | null {
  if (event.type !== "dashboard.task_board.updated") return null;
  const taskId = readEventString(event.data, "task_id");
  if (!taskId) return null;
  return {
    taskId,
    prevColumn: readEventString(event.data, "prev_column") || null,
    nextColumn: readEventString(event.data, "next_column") || null,
    needsYouCount: Math.max(0, readEventInt(event.data, "needs_you_count", 0)),
    activeWorkerCount: Math.max(0, readEventInt(event.data, "active_worker_count", 0)),
    ts: readEventString(event.data, "ts") || null,
  };
}

export function parseServerDrainingEvent(
  event: DesktopRealtimeEvent,
  frameRetryMs?: number | null,
): ServerDrainingEventPayload | null {
  if (event.type !== "server_draining") return null;
  const rawRetry =
    typeof event.data.retry_ms === "number" && Number.isFinite(event.data.retry_ms)
      ? event.data.retry_ms
      : typeof frameRetryMs === "number" && Number.isFinite(frameRetryMs)
        ? frameRetryMs
        : DEFAULT_DRAIN_RETRY_MS;
  return {
    reason: readEventString(event.data, "reason") || "restart",
    retryMs: clampDrainRetryMs(rawRetry),
  };
}

export function buildSseStreamUrl(
  baseUrl: string,
  topics?: string[],
  lastEventId?: string | null,
): string {
  const origin = new URL(baseUrl).origin;
  const cleanedTopics = (topics ?? [])
    .map((t) => t.trim())
    .filter((t) => t.length > 0);
  const cleanedCursor = typeof lastEventId === "string" ? lastEventId.trim() : "";
  const params = new URLSearchParams();
  if (cleanedTopics.length > 0) {
    params.set("topics", cleanedTopics.join(","));
  }
  if (cleanedCursor.length > 0) {
    params.set("last_event_id", cleanedCursor);
  }
  const qs = params.toString();
  return qs ? `${origin}/api/v1/events/stream?${qs}` : `${origin}/api/v1/events/stream`;
}

interface StreamingRequestOptions {
  url: string;
  method: "GET" | "POST";
  headers: Record<string, string>;
  body?: string;
  pinnedSha256?: string | null;
  connectTimeoutMs?: number;
  onResponse: (res: http.IncomingMessage) => void;
  onError: (err: Error) => void;
}

function openStreamingHttpRequest(opts: StreamingRequestOptions): { abort: () => void } {
  const parsed = new URL(opts.url);
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    opts.onError(new Error(`Unsupported SSE protocol: ${parsed.protocol}`));
    return { abort: () => {} };
  }

  let normalizedPin: string | null = null;
  if (opts.pinnedSha256 && opts.pinnedSha256.trim()) {
    try {
      normalizedPin = normalizeCertFingerprint(opts.pinnedSha256);
    } catch (err) {
      opts.onError(err instanceof Error ? err : new Error(String(err)));
      return { abort: () => {} };
    }
  }

  const reqHeaders: Record<string, string> = {
    Accept: "text/event-stream",
    "Cache-Control": "no-cache",
    ...opts.headers,
  };
  if (opts.body !== undefined && !("Content-Length" in reqHeaders)) {
    reqHeaders["Content-Length"] = String(Buffer.byteLength(opts.body, "utf8"));
  }

  const commonOpts: http.RequestOptions = {
    protocol: parsed.protocol,
    hostname: parsed.hostname,
    port: parsed.port || (parsed.protocol === "https:" ? 443 : 80),
    path: `${parsed.pathname}${parsed.search}`,
    method: opts.method,
    headers: reqHeaders,
    agent: false,
  };

  let aborted = false;
  let connectTimer: NodeJS.Timeout | null = null;
  let activeResponse: http.IncomingMessage | null = null;

  const clearConnectTimer = () => {
    if (connectTimer) {
      clearTimeout(connectTimer);
      connectTimer = null;
    }
  };

  const handleResponse = (res: http.IncomingMessage) => {
    clearConnectTimer();
    activeResponse = res;
    if (aborted) {
      res.destroy();
      return;
    }
    opts.onResponse(res);
  };

  let req: http.ClientRequest;
  if (parsed.protocol === "https:") {
    const httpsOpts: https.RequestOptions = {
      ...commonOpts,
      rejectUnauthorized: normalizedPin ? false : true,
      checkServerIdentity: normalizedPin
        ? (_host: string, cert: PeerCertificate) => {
            if (!cert || !cert.raw || cert.raw.length === 0) {
              return new Error("Missing server certificate DER bytes");
            }
            const actual = computeDerSha256Hex(cert.raw);
            if (actual !== normalizedPin) {
              return new Error(`TLS certificate pin mismatch (got sha256:${actual})`);
            }
            return undefined;
          }
        : undefined,
    };
    req = https.request(httpsOpts, handleResponse);
    if (normalizedPin) {
      req.on("socket", (socket) => {
        socket.on("secureConnect", () => {
          const tlsSocket = socket as TLSSocket;
          const peerCert = tlsSocket.getPeerCertificate(false);
          if (!peerCert || !peerCert.raw || peerCert.raw.length === 0) {
            req.destroy(new Error("Missing peer certificate for pinned TLS verification"));
            return;
          }
          const actual = computeDerSha256Hex(peerCert.raw);
          if (actual !== normalizedPin) {
            req.destroy(new Error(`TLS certificate pin mismatch (got sha256:${actual})`));
          }
        });
      });
    }
  } else {
    req = http.request(commonOpts, handleResponse);
  }

  req.on("error", (err) => {
    clearConnectTimer();
    if (!aborted) {
      opts.onError(err);
    }
  });

  const timeoutMs = opts.connectTimeoutMs ?? 10_000;
  if (timeoutMs > 0) {
    connectTimer = setTimeout(() => {
      connectTimer = null;
      if (!aborted) {
        req.destroy(new Error(`SSE connect timed out after ${timeoutMs}ms`));
      }
    }, timeoutMs);
  }

  if (opts.body !== undefined) {
    req.write(opts.body);
  }
  req.end();

  return {
    abort: () => {
      if (aborted) return;
      aborted = true;
      clearConnectTimer();
      try {
        activeResponse?.destroy();
      } catch {
        // Ignore teardown errors
      }
      try {
        req.destroy();
      } catch {
        // Ignore teardown errors
      }
    },
  };
}

export const DEFAULT_SSE_IDLE_TIMEOUT_MS = 45_000;

export interface MainSseClientOptions {
  getTarget: () => Promise<SseTargetAuth | null>;
  onEvent: (event: DesktopRealtimeEvent) => void;
  onConnectionChange?: (connected: boolean) => void;
  onResyncRequired?: (event: DesktopRealtimeEvent) => void;
  backoffScheduleMs?: readonly number[];
  connectTimeoutMs?: number;
  idleTimeoutMs?: number;
}

export class CoalescedRefreshScheduler {
  private readonly debounceMs: number;
  private readonly maxWaitMs: number;
  private readonly task: () => void | Promise<void>;
  private debounceTimer: NodeJS.Timeout | null = null;
  private maxWaitTimer: NodeJS.Timeout | null = null;
  private inFlight = false;
  private dirtyWhileInFlight = false;
  private cancelled = false;

  constructor(options: {
    debounceMs: number;
    maxWaitMs: number;
    task: () => void | Promise<void>;
  }) {
    this.debounceMs = Math.max(0, options.debounceMs);
    this.maxWaitMs = Math.max(this.debounceMs, options.maxWaitMs);
    this.task = options.task;
  }

  trigger(): void {
    this.cancelled = false;
    if (this.inFlight) {
      this.dirtyWhileInFlight = true;
      return;
    }
    if (this.debounceTimer) {
      clearTimeout(this.debounceTimer);
    }
    this.debounceTimer = setTimeout(() => {
      this.flush();
    }, this.debounceMs);
    if (!this.maxWaitTimer) {
      this.maxWaitTimer = setTimeout(() => {
        this.flush();
      }, this.maxWaitMs);
    }
  }

  cancel(): void {
    this.cancelled = true;
    this.dirtyWhileInFlight = false;
    this.clearTimers();
  }

  private clearTimers(): void {
    if (this.debounceTimer) {
      clearTimeout(this.debounceTimer);
      this.debounceTimer = null;
    }
    if (this.maxWaitTimer) {
      clearTimeout(this.maxWaitTimer);
      this.maxWaitTimer = null;
    }
  }

  private flush(): void {
    this.clearTimers();
    if (this.cancelled) return;
    if (this.inFlight) {
      this.dirtyWhileInFlight = true;
      return;
    }
    this.inFlight = true;
    this.dirtyWhileInFlight = false;
    Promise.resolve()
      .then(() => this.task())
      .catch(() => {})
      .finally(() => {
        this.inFlight = false;
        if (!this.cancelled && this.dirtyWhileInFlight) {
          this.dirtyWhileInFlight = false;
          this.trigger();
        }
      });
  }
}

/**
 * Persistent Electron main-process SSE client subscribed to `GET /api/v1/events/stream`.
 * Tracks `Last-Event-ID`, performs exponential reconnect backoff (`1s -> 2s -> 4s -> 8s -> 15s`),
 * handles `connected`, `server_draining`, `resync_required`, and macOS sleep/wake resume,
 * and notifies connection-state transitions so fallback polling runs only while disconnected.
 */
export class MainSseClient {
  private readonly getTarget: MainSseClientOptions["getTarget"];
  private readonly onEvent: MainSseClientOptions["onEvent"];
  private readonly onConnectionChange?: MainSseClientOptions["onConnectionChange"];
  private readonly onResyncRequired?: MainSseClientOptions["onResyncRequired"];
  private readonly backoffScheduleMs: readonly number[];
  private readonly connectTimeoutMs: number;
  private readonly idleTimeoutMs: number;

  private running = false;
  private connected = false;
  private generation = 0;
  private attempt = 0;
  private lastEventId: string | null = null;
  private activeAbort: (() => void) | null = null;
  private reconnectTimer: NodeJS.Timeout | null = null;

  constructor(options: MainSseClientOptions) {
    this.getTarget = options.getTarget;
    this.onEvent = options.onEvent;
    this.onConnectionChange = options.onConnectionChange;
    this.onResyncRequired = options.onResyncRequired;
    this.backoffScheduleMs = options.backoffScheduleMs ?? SSE_BACKOFF_SCHEDULE_MS;
    this.connectTimeoutMs = options.connectTimeoutMs ?? 10_000;
    this.idleTimeoutMs = options.idleTimeoutMs ?? DEFAULT_SSE_IDLE_TIMEOUT_MS;
  }

  isConnected(): boolean {
    return this.connected;
  }

  getLastEventId(): string | null {
    return this.lastEventId;
  }

  start(): void {
    if (this.running) return;
    this.running = true;
    this.generation += 1;
    void this.connectLoop(this.generation);
  }

  stop(): void {
    this.running = false;
    this.generation += 1;
    this.clearReconnectTimer();
    this.abortActive();
    this.setConnected(false);
  }

  restart(resetCursor = false): void {
    if (resetCursor) {
      this.lastEventId = null;
    }
    this.attempt = 0;
    this.clearReconnectTimer();
    this.abortActive();
    this.setConnected(false);
    this.running = true;
    this.generation += 1;
    void this.connectLoop(this.generation);
  }

  /**
   * Called on macOS `powerMonitor` resume-from-sleep events. Drops any stale
   * pre-sleep socket and immediately reconnects while preserving `lastEventId`
   * so missed frames replay seamlessly (or trigger `resync_required`).
   */
  handleSystemResume(): void {
    if (!this.running) return;
    this.attempt = 0;
    this.clearReconnectTimer();
    this.abortActive();
    this.setConnected(false);
    this.generation += 1;
    void this.connectLoop(this.generation);
  }

  private setConnected(next: boolean): void {
    if (this.connected === next) return;
    this.connected = next;
    this.onConnectionChange?.(next);
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private abortActive(): void {
    const abort = this.activeAbort;
    this.activeAbort = null;
    if (abort) {
      abort();
    }
  }

  private scheduleReconnect(gen: number, immediate = false, overrideDelayMs?: number): void {
    if (!this.running || gen !== this.generation) return;
    this.clearReconnectTimer();
    this.setConnected(false);

    let delayMs: number;
    if (typeof overrideDelayMs === "number" && Number.isFinite(overrideDelayMs)) {
      this.attempt = 0;
      delayMs = Math.max(0, Math.floor(overrideDelayMs));
    } else if (immediate) {
      this.attempt = 0;
      delayMs = 50;
    } else {
      this.attempt += 1;
      delayMs = computeSseBackoffMs(this.attempt, this.backoffScheduleMs);
    }

    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.running || gen !== this.generation) return;
      void this.connectLoop(gen);
    }, delayMs);
  }

  private async connectLoop(gen: number): Promise<void> {
    if (!this.running || gen !== this.generation) return;

    let target: SseTargetAuth | null;
    try {
      target = await this.getTarget();
    } catch {
      this.scheduleReconnect(gen);
      return;
    }

    if (!this.running || gen !== this.generation) return;
    if (!target || !target.baseUrl) {
      this.scheduleReconnect(gen);
      return;
    }

    let streamUrl: string;
    try {
      streamUrl = buildSseStreamUrl(target.baseUrl, target.topics, this.lastEventId);
    } catch {
      this.scheduleReconnect(gen);
      return;
    }

    const headers: Record<string, string> = {};
    if (target.bearerToken && target.bearerToken.trim()) {
      headers.Authorization = `Bearer ${target.bearerToken.trim()}`;
    } else if (target.cookieHeader && target.cookieHeader.trim()) {
      headers.Cookie = target.cookieHeader.trim();
    }
    if (this.lastEventId) {
      headers["Last-Event-ID"] = this.lastEventId;
    }

    let settled = false;
    let idleTimer: NodeJS.Timeout | null = null;
    const clearIdleTimer = () => {
      if (idleTimer) {
        clearTimeout(idleTimer);
        idleTimer = null;
      }
    };
    const finishAndReconnect = (immediate = false, overrideDelayMs?: number) => {
      if (settled) return;
      settled = true;
      clearIdleTimer();
      this.activeAbort = null;
      this.scheduleReconnect(gen, immediate, overrideDelayMs);
    };

    const parser = new SseFrameParser(this.lastEventId);

    const handle = openStreamingHttpRequest({
      url: streamUrl,
      method: "GET",
      headers,
      pinnedSha256: target.pinnedSha256,
      connectTimeoutMs: this.connectTimeoutMs,
      onResponse: (res) => {
        if (!this.running || gen !== this.generation) {
          res.destroy();
          return;
        }
        const status = res.statusCode ?? 0;
        const rawContentType = res.headers["content-type"];
        const contentType = Array.isArray(rawContentType)
          ? rawContentType.join("; ").toLowerCase()
          : typeof rawContentType === "string"
            ? rawContentType.toLowerCase()
            : "";
        if (status < 200 || status >= 300 || !contentType.includes("text/event-stream")) {
          res.resume();
          finishAndReconnect(false);
          return;
        }

        const resetIdleTimer = () => {
          clearIdleTimer();
          if (this.idleTimeoutMs > 0) {
            idleTimer = setTimeout(() => {
              idleTimer = null;
              if (!this.running || gen !== this.generation || settled) return;
              res.destroy();
              finishAndReconnect(false);
            }, this.idleTimeoutMs);
          }
        };

        this.attempt = 0;
        this.setConnected(true);
        resetIdleTimer();

        const processFrames = (frames: SseFrame[]): boolean => {
          for (const frame of frames) {
            if (!this.running || gen !== this.generation) return true;
            const parsedEvent = parseRealtimeEvent(frame);
            if (parsedEvent.type === "connected") {
              // Handshake must not advance the replay cursor before buffered frames arrive.
              parser.lastEventId = this.lastEventId;
              this.attempt = 0;
              this.setConnected(true);
              this.onEvent(parsedEvent);
              continue;
            }
            if (parsedEvent.type === "server_draining") {
              parser.lastEventId = this.lastEventId;
              const drainInfo = parseServerDrainingEvent(parsedEvent, frame.retryMs);
              const retryMs = drainInfo ? drainInfo.retryMs : DEFAULT_DRAIN_RETRY_MS;
              this.attempt = 0;
              this.onEvent(parsedEvent);
              res.destroy();
              finishAndReconnect(false, retryMs);
              return true;
            }
            if (parsedEvent.type === "resync_required") {
              this.lastEventId = null;
              parser.lastEventId = null;
              this.onResyncRequired?.(parsedEvent);
              this.onEvent(parsedEvent);
              res.destroy();
              finishAndReconnect(true);
              return true;
            }
            if (frame.id !== null) {
              this.lastEventId = frame.id;
            }
            this.onEvent(parsedEvent);
          }
          return false;
        };

        res.on("data", (chunk: Buffer | string) => {
          if (!this.running || gen !== this.generation) return;
          resetIdleTimer();
          const frames = parser.feed(chunk);
          processFrames(frames);
        });

        res.on("end", () => {
          if (!this.running || gen !== this.generation) return;
          const trailing = parser.finish();
          if (!processFrames(trailing)) {
            finishAndReconnect(false);
          }
        });

        res.on("close", () => {
          if (!this.running || gen !== this.generation) return;
          finishAndReconnect(false);
        });

        res.on("error", () => {
          if (!this.running || gen !== this.generation) return;
          finishAndReconnect(false);
        });
      },
      onError: () => {
        finishAndReconnect(false);
      },
    });

    this.activeAbort = () => {
      clearIdleTimer();
      handle.abort();
    };
  }
}

export interface ReplyEventStreamParams {
  baseUrl: string;
  correlationId: string;
  lastEventId?: string | null;
  bearerToken?: string | null;
  cookieHeader?: string | null;
  pinnedSha256?: string | null;
  connectTimeoutMs?: number;
  onEvent: (event: DesktopRealtimeEvent) => void;
  onError?: (error: Error) => void;
  onEnd?: () => void;
}

/**
 * Streams a single Quick Ask / operator chat reply from
 * `POST /api/v1/operator_chat/reply_events` with full support for
 * `answer.thinking`, `agent.tool.start`, `agent.tool`, `answer.delta`, `answer.final`,
 * `turn.started`, `agent.phase`, `task.event`, `system.event`, and `heartbeat`.
 */
export function streamOperatorReplyEvents(params: ReplyEventStreamParams): { abort: () => void } {
  const origin = new URL(params.baseUrl).origin;
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };
  if (params.bearerToken && params.bearerToken.trim()) {
    headers.Authorization = `Bearer ${params.bearerToken.trim()}`;
  } else if (params.cookieHeader && params.cookieHeader.trim()) {
    headers.Cookie = params.cookieHeader.trim();
  }
  const cleanedLastEventId =
    typeof params.lastEventId === "string" && params.lastEventId.trim()
      ? params.lastEventId.trim()
      : null;
  if (cleanedLastEventId) {
    headers["Last-Event-ID"] = cleanedLastEventId;
  }

  let finished = false;
  const parser = new SseFrameParser(cleanedLastEventId);

  const emitEnd = () => {
    if (finished) return;
    finished = true;
    params.onEnd?.();
  };

  const emitError = (err: Error) => {
    if (finished) return;
    finished = true;
    params.onError?.(err);
  };

  const reqPayload: Record<string, unknown> = { correlation_id: params.correlationId };

  const handle = openStreamingHttpRequest({
    url: `${origin}/api/v1/operator_chat/reply_events`,
    method: "POST",
    headers,
    body: JSON.stringify(reqPayload),
    pinnedSha256: params.pinnedSha256,
    connectTimeoutMs: params.connectTimeoutMs ?? 10_000,
    onResponse: (res) => {
      const status = res.statusCode ?? 0;
      if (status < 200 || status >= 300) {
        const chunks: Buffer[] = [];
        res.on("data", (c: Buffer | string) => {
          chunks.push(typeof c === "string" ? Buffer.from(c) : c);
        });
        res.on("end", () => {
          const snippet = Buffer.concat(chunks).toString("utf8").slice(0, 200);
          emitError(new Error(`Reply event stream failed with HTTP ${status}${snippet ? `: ${snippet}` : ""}`));
        });
        res.on("error", (err) => emitError(err));
        return;
      }

      res.on("data", (chunk: Buffer | string) => {
        if (finished) return;
        for (const frame of parser.feed(chunk)) {
          params.onEvent(parseRealtimeEvent(frame));
        }
      });

      res.on("end", () => {
        if (finished) return;
        for (const frame of parser.finish()) {
          params.onEvent(parseRealtimeEvent(frame));
        }
        emitEnd();
      });

      res.on("close", () => {
        emitEnd();
      });

      res.on("error", (err) => {
        emitError(err);
      });
    },
    onError: (err) => {
      emitError(err);
    },
  });

  return {
    abort: () => {
      finished = true;
      handle.abort();
    },
  };
}
