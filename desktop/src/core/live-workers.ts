import { type ServerAuthParams, directHttpRequest } from "./local-auth";

export type LiveWorkerRoleKind = "work" | "review";
export type LiveWorkerState =
  | "starting"
  | "working"
  | "idle"
  | "stopping"
  | "released"
  | "failed";
export type LiveWorkerTransportMode = "duplex_chat" | "per_turn_fallback";
export type LiveWorkerReviewVerdict = "pending" | "approved" | "changes_requested" | null;
export type LiveWorkerCoordinatorMode = "employee" | "planner";
export type LiveWorkerMessageKind = "instruct" | "question" | "answer" | "status";
export type LiveWorkerDeliveryMode = "steer" | "interrupt" | "queue";
export type LiveWorkerInterruptStatus =
  | "interrupted"
  | "steered"
  | "dispatched_idle"
  | "resumed"
  | "queued_after_turn";

export interface LiveWorkerSeatItem {
  dispatchId: string;
  taskId: string;
  managerId: string;
  seatKey: string;
  roleKind: LiveWorkerRoleKind;
  roleKey: string;
  roleCharter: string;
  title: string;
  state: LiveWorkerState;
  transportMode: LiveWorkerTransportMode;
  turnCount: number;
  cacheHitRatio: number;
  reviewVerdict: LiveWorkerReviewVerdict;
  lastSummary: string | null;
}

export interface LiveWorkersListResult {
  supported: boolean;
  taskId: string;
  coordinatorMode: LiveWorkerCoordinatorMode | null;
  coordinatorSessionKey: string | null;
  reviewEnabled: boolean;
  globalReviewEnabled: boolean;
  taskReviewOverride: boolean | null;
  workers: LiveWorkerSeatItem[];
}

export interface LiveWorkerSendResult {
  taskId: string;
  to: string;
  matchedDispatches: string[];
  deliveryMode: string;
  interruptStatus: LiveWorkerInterruptStatus | string;
  messageId: number | null;
}

export interface LiveWorkersSetReviewResult {
  taskId: string | null;
  reviewEnabled: boolean;
  globalReviewEnabled: boolean;
  taskReviewOverride: boolean | null;
  reviewerDispatchId: string | null;
}

export interface QuickAskManagerSessionRow {
  sessionKind: "operator" | "task";
  sessionId: string;
  key: string;
  managerId: string;
  name: string;
  state: "active" | "archived";
  lastActiveAt: string | null;
  taskId?: string;
  taskStatus?: string | null;
  coordinatorMode?: string | null;
  activeWorkerCount?: number;
  totalWorkerCount?: number;
}

function buildJsonAuthHeaders(
  bearerToken?: string | null,
  cookieHeader?: string | null,
): Record<string, string> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (bearerToken && bearerToken.trim()) {
    headers.Authorization = `Bearer ${bearerToken.trim()}`;
  } else if (cookieHeader && cookieHeader.trim()) {
    headers.Cookie = cookieHeader.trim();
  }
  return headers;
}

function normalizeWorkerState(raw: unknown): LiveWorkerState {
  switch (raw) {
    case "starting":
    case "working":
    case "idle":
    case "stopping":
    case "released":
    case "failed":
      return raw;
    default:
      return "idle";
  }
}

function normalizeWorkerRoleKind(raw: unknown): LiveWorkerRoleKind {
  return raw === "review" ? "review" : "work";
}

function normalizeTransportMode(raw: unknown): LiveWorkerTransportMode {
  return raw === "per_turn_fallback" ? "per_turn_fallback" : "duplex_chat";
}

function normalizeReviewVerdict(raw: unknown): LiveWorkerReviewVerdict {
  if (raw === "pending" || raw === "approved" || raw === "changes_requested") {
    return raw;
  }
  return null;
}

function normalizeCoordinatorMode(raw: unknown): LiveWorkerCoordinatorMode | null {
  if (raw === "employee" || raw === "planner") {
    return raw;
  }
  return null;
}

function toNonNegativeInt(raw: unknown): number {
  return typeof raw === "number" && Number.isFinite(raw) && raw >= 0 ? Math.floor(raw) : 0;
}

function toFiniteRatio(raw: unknown): number {
  return typeof raw === "number" && Number.isFinite(raw) ? raw : 0;
}

/**
 * Build the request payload for `POST /api/v1/manager_sessions/create`.
 * Preserves the default `"manager"` shorthand while passing `manager_id` for peer Digital Employees.
 */
export function buildCreateManagerSessionBody(
  name: string,
  managerId = "manager",
): { name: string; manager_id?: string } {
  const cleanManagerId = typeof managerId === "string" ? managerId.trim() : "";
  if (cleanManagerId && cleanManagerId !== "manager") {
    return { name, manager_id: cleanManagerId };
  }
  return { name };
}

/**
 * Extract `<task_id>` from a Digital Employee task session key (`task:web:<task_id>`).
 */
export function extractTaskIdFromSessionKey(rawKey: string | null | undefined): string | null {
  if (typeof rawKey !== "string") return null;
  const trimmed = rawKey.trim();
  if (!trimmed.startsWith("task:web:")) return null;
  const taskId = trimmed.slice("task:web:".length).trim();
  return taskId || null;
}

/**
 * Parse `POST /api/v1/manager_sessions/list` response body into normalized Quick Ask
 * operator and per-task session rows.
 */
export function parseManagerSessionRows(
  rawBody: string,
  defaultManagerId = "manager",
): QuickAskManagerSessionRow[] {
  try {
    const parsed = JSON.parse(rawBody) as {
      status?: string;
      result?: {
        sessions?: Array<{
          kind?: string;
          key?: string;
          name?: string;
          session_id?: string;
          manager_id?: string;
          state?: string;
          last_active_at?: string | null;
          created_at?: string | null;
          task_id?: string;
          task_status?: string | null;
          coordinator_mode?: string | null;
          active_worker_count?: number;
          total_worker_count?: number;
        }>;
      };
    };
    const rows =
      parsed.status === "ok" && Array.isArray(parsed.result?.sessions)
        ? parsed.result.sessions
        : [];

    const out: QuickAskManagerSessionRow[] = [];
    for (const row of rows) {
      if (!row || typeof row !== "object") continue;
      const managerId =
        typeof row.manager_id === "string" && row.manager_id.trim()
          ? row.manager_id.trim()
          : defaultManagerId || "manager";
      const state: "active" | "archived" = row.state === "archived" ? "archived" : "active";
      const lastActiveAt = row.last_active_at ?? row.created_at ?? null;

      if (row.kind === "operator") {
        const sid = typeof row.session_id === "string" ? row.session_id.trim() : "";
        if (!sid) continue;
        out.push({
          sessionKind: "operator",
          sessionId: sid,
          key: typeof row.key === "string" && row.key.trim() ? row.key.trim() : sid,
          managerId,
          name: typeof row.name === "string" ? row.name.trim() : "",
          state,
          lastActiveAt,
        });
      } else if (row.kind === "task") {
        const rawKey = typeof row.key === "string" ? row.key.trim() : "";
        const rawSid = typeof row.session_id === "string" ? row.session_id.trim() : "";
        const explicitTaskId = typeof row.task_id === "string" ? row.task_id.trim() : "";
        const taskId =
          explicitTaskId ||
          extractTaskIdFromSessionKey(rawKey) ||
          extractTaskIdFromSessionKey(rawSid);
        if (!taskId) continue;
        const sessionId = rawSid || rawKey || `task:web:${taskId}`;
        const key = rawKey || sessionId;
        const activeWorkerCount =
          typeof row.active_worker_count === "number" && Number.isFinite(row.active_worker_count)
            ? Math.max(0, Math.floor(row.active_worker_count))
            : undefined;
        const totalWorkerCount =
          typeof row.total_worker_count === "number" && Number.isFinite(row.total_worker_count)
            ? Math.max(0, Math.floor(row.total_worker_count))
            : undefined;
        out.push({
          sessionKind: "task",
          sessionId,
          key,
          managerId,
          name: typeof row.name === "string" ? row.name.trim() : "",
          state,
          lastActiveAt,
          taskId,
          taskStatus:
            typeof row.task_status === "string" && row.task_status.trim()
              ? row.task_status.trim()
              : null,
          coordinatorMode:
            typeof row.coordinator_mode === "string" && row.coordinator_mode.trim()
              ? row.coordinator_mode.trim()
              : null,
          activeWorkerCount,
          totalWorkerCount,
        });
      }
    }
    return out;
  } catch {
    return [];
  }
}

export async function fetchLiveWorkers(
  params: ServerAuthParams & { taskId: string },
): Promise<LiveWorkersListResult> {
  const taskId = typeof params.taskId === "string" ? params.taskId.trim() : "";
  if (!taskId) {
    return {
      supported: false,
      taskId: "",
      coordinatorMode: null,
      coordinatorSessionKey: null,
      reviewEnabled: false,
      globalReviewEnabled: false,
      taskReviewOverride: null,
      workers: [],
    };
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/live_workers/list`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify({ task_id: taskId }),
    timeoutMs: params.timeoutMs ?? 4000,
    pinnedSha256: params.pinnedSha256,
  });

  // Gracefully degrade against older Looper servers that do not expose Wave 2 endpoints.
  if (res.statusCode === 404) {
    return {
      supported: false,
      taskId,
      coordinatorMode: null,
      coordinatorSessionKey: null,
      reviewEnabled: false,
      globalReviewEnabled: false,
      taskReviewOverride: null,
      workers: [],
    };
  }

  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Failed to fetch live workers (HTTP ${res.statusCode})`);
  }

  const parsed = JSON.parse(res.body) as {
    status?: string;
    error?: { message?: string };
    result?: {
      task_id?: string;
      coordinator_mode?: string;
      coordinator_session_key?: string | null;
      review_enabled?: boolean;
      global_review_enabled?: boolean;
      task_review_override?: boolean | null;
      workers?: Array<{
        dispatch_id?: string;
        task_id?: string;
        manager_id?: string;
        seat_key?: string;
        role_kind?: string;
        role_key?: string;
        role_charter?: string;
        title?: string;
        state?: string;
        transport_mode?: string;
        turn_count?: number;
        cache_hit_ratio?: number;
        review_verdict?: string | null;
        last_summary?: string | null;
      }>;
    };
  };

  if (parsed.status !== "ok" || !parsed.result) {
    throw new Error(parsed.error?.message || "Server rejected live workers list request");
  }

  const rawWorkers = Array.isArray(parsed.result.workers) ? parsed.result.workers : [];
  const workers: LiveWorkerSeatItem[] = [];
  for (const row of rawWorkers) {
    if (!row || typeof row !== "object") continue;
    const seatKey = typeof row.seat_key === "string" ? row.seat_key.trim() : "";
    const dispatchId = typeof row.dispatch_id === "string" ? row.dispatch_id.trim() : "";
    if (!seatKey && !dispatchId) continue;
    workers.push({
      dispatchId: dispatchId || seatKey,
      taskId: typeof row.task_id === "string" && row.task_id.trim() ? row.task_id.trim() : taskId,
      managerId:
        typeof row.manager_id === "string" && row.manager_id.trim()
          ? row.manager_id.trim()
          : "manager",
      seatKey: seatKey || dispatchId,
      roleKind: normalizeWorkerRoleKind(row.role_kind),
      roleKey: typeof row.role_key === "string" ? row.role_key.trim() : "",
      roleCharter: typeof row.role_charter === "string" ? row.role_charter : "",
      title: typeof row.title === "string" && row.title.trim() ? row.title.trim() : seatKey || dispatchId,
      state: normalizeWorkerState(row.state),
      transportMode: normalizeTransportMode(row.transport_mode),
      turnCount: toNonNegativeInt(row.turn_count),
      cacheHitRatio: toFiniteRatio(row.cache_hit_ratio),
      reviewVerdict: normalizeReviewVerdict(row.review_verdict),
      lastSummary: typeof row.last_summary === "string" ? row.last_summary : null,
    });
  }

  return {
    supported: true,
    taskId:
      typeof parsed.result.task_id === "string" && parsed.result.task_id.trim()
        ? parsed.result.task_id.trim()
        : taskId,
    coordinatorMode: normalizeCoordinatorMode(parsed.result.coordinator_mode),
    coordinatorSessionKey:
      typeof parsed.result.coordinator_session_key === "string"
        ? parsed.result.coordinator_session_key
        : null,
    reviewEnabled: Boolean(parsed.result.review_enabled),
    globalReviewEnabled: Boolean(parsed.result.global_review_enabled),
    taskReviewOverride:
      typeof parsed.result.task_review_override === "boolean"
        ? parsed.result.task_review_override
        : null,
    workers,
  };
}

export async function sendLiveWorkerMessage(
  params: ServerAuthParams & {
    taskId: string;
    to: string;
    body: string;
    kind?: LiveWorkerMessageKind;
    delivery?: LiveWorkerDeliveryMode;
    interrupt?: boolean;
    keepOpen?: boolean;
  },
): Promise<LiveWorkerSendResult> {
  const taskId = typeof params.taskId === "string" ? params.taskId.trim() : "";
  const to = typeof params.to === "string" ? params.to.trim() : "";
  const body = typeof params.body === "string" ? params.body.trim() : "";
  if (!taskId) {
    throw new Error("Live worker taskId must not be empty");
  }
  if (!to) {
    throw new Error("Live worker target seat must not be empty");
  }
  if (!body) {
    throw new Error("Live worker message body must not be empty");
  }

  const isInterrupt = Boolean(params.interrupt) || params.delivery === "interrupt";
  const delivery: LiveWorkerDeliveryMode =
    params.delivery ?? (isInterrupt ? "interrupt" : "steer");

  const payload: Record<string, unknown> = {
    task_id: taskId,
    to,
    body,
    delivery,
    interrupt: isInterrupt,
  };
  if (params.kind) {
    payload.kind = params.kind;
  }
  if (typeof params.keepOpen === "boolean") {
    payload.keep_open = params.keepOpen;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/live_workers/send`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 8000,
    pinnedSha256: params.pinnedSha256,
  });

  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Live worker send failed with HTTP ${res.statusCode}: ${res.body.slice(0, 200)}`);
  }

  const parsed = JSON.parse(res.body) as {
    status?: string;
    error?: { message?: string };
    result?: {
      task_id?: string;
      to?: string;
      matched_dispatches?: string[];
      delivery_mode?: string;
      interrupt_status?: string;
      message_id?: number | null;
    };
  };

  if (parsed.status !== "ok" || !parsed.result) {
    throw new Error(parsed.error?.message || "Server rejected live worker message");
  }

  return {
    taskId:
      typeof parsed.result.task_id === "string" && parsed.result.task_id.trim()
        ? parsed.result.task_id.trim()
        : taskId,
    to: typeof parsed.result.to === "string" && parsed.result.to.trim() ? parsed.result.to.trim() : to,
    matchedDispatches: Array.isArray(parsed.result.matched_dispatches)
      ? parsed.result.matched_dispatches.filter((id): id is string => typeof id === "string")
      : [],
    deliveryMode:
      typeof parsed.result.delivery_mode === "string" ? parsed.result.delivery_mode : delivery,
    interruptStatus:
      typeof parsed.result.interrupt_status === "string"
        ? parsed.result.interrupt_status
        : isInterrupt
          ? "interrupted"
          : "steered",
    messageId:
      typeof parsed.result.message_id === "number" && Number.isFinite(parsed.result.message_id)
        ? parsed.result.message_id
        : null,
  };
}

export async function setLiveWorkersReview(
  params: ServerAuthParams & {
    taskId?: string;
    enabled: boolean;
    applyGlobally?: boolean;
  },
): Promise<LiveWorkersSetReviewResult> {
  const payload: Record<string, unknown> = {
    enabled: Boolean(params.enabled),
  };
  const cleanTaskId = typeof params.taskId === "string" ? params.taskId.trim() : "";
  if (cleanTaskId) {
    payload.task_id = cleanTaskId;
  }
  if (typeof params.applyGlobally === "boolean") {
    payload.apply_globally = params.applyGlobally;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/live_workers/set_review`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });

  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Set review failed with HTTP ${res.statusCode}: ${res.body.slice(0, 200)}`);
  }

  const parsed = JSON.parse(res.body) as {
    status?: string;
    error?: { message?: string };
    result?: {
      task_id?: string | null;
      review_enabled?: boolean;
      global_review_enabled?: boolean;
      task_review_override?: boolean | null;
      reviewer_dispatch_id?: string | null;
    };
  };

  if (parsed.status !== "ok" || !parsed.result) {
    throw new Error(parsed.error?.message || "Server rejected review toggle request");
  }

  return {
    taskId: typeof parsed.result.task_id === "string" ? parsed.result.task_id : cleanTaskId || null,
    reviewEnabled: Boolean(parsed.result.review_enabled),
    globalReviewEnabled: Boolean(parsed.result.global_review_enabled),
    taskReviewOverride:
      typeof parsed.result.task_review_override === "boolean"
        ? parsed.result.task_review_override
        : null,
    reviewerDispatchId:
      typeof parsed.result.reviewer_dispatch_id === "string"
        ? parsed.result.reviewer_dispatch_id
        : null,
  };
}
