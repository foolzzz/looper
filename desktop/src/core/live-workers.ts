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

export interface LiveWorkerConsensusConcern {
  threadId: number;
  messageId: number;
  from: string;
  to: string[];
  bodyPreview: string;
}

export interface LiveWorkerConsensus {
  ready: boolean;
  agreedSeats: string[];
  workingSeats: string[];
  openConcerns: LiveWorkerConsensusConcern[];
}

export interface LiveWorkersListResult {
  supported: boolean;
  taskId: string;
  coordinatorMode: LiveWorkerCoordinatorMode | null;
  coordinatorSessionKey: string | null;
  reviewEnabled: boolean;
  globalReviewEnabled: boolean;
  taskReviewOverride: boolean | null;
  consensus?: LiveWorkerConsensus;
  workers: LiveWorkerSeatItem[];
}

export type ResidentSpecialistScope = "global" | "project";

export interface ResidentSpecialistItem {
  id: string;
  scope: ResidentSpecialistScope;
  projectId: string | null;
  slug: string;
  displayName: string;
  roleKind: LiveWorkerRoleKind;
  roleKey: string;
  charter: string;
  ownedPaths: string[];
  status: "active" | "archived";
  directChatEnabled: boolean;
  memoryVersion: number | null;
  memoryUpdatedAt: string | null;
  hasPendingDraft: boolean;
  activeDispatchCount: number;
  activeDirectChatDispatchId: string | null;
  activeDirectChatSessionId: string | null;
}

export interface ResidentSpecialistsListResult {
  supported: boolean;
  specialists: ResidentSpecialistItem[];
}

export interface WorktreeDirtyConflictDetails {
  reason: "worktree_dirty";
  branch: string;
  dirtyFiles: string[];
  unmergedCommits: string[];
  worktreePath: string;
}

export type CloseDirectChatResult =
  | {
      ok: true;
      dispatchId: string;
      state: string;
      worktreeRemoved: boolean;
    }
  | {
      ok: false;
      conflict: WorktreeDirtyConflictDetails;
      message: string;
    };

export interface TaskCollaborationScorecard {
  taskId: string;
  coordinatorMode: string;
  status: string;
  deliverySpeed: {
    endToEndWallClockMs: number;
    activeWallClockMs: number;
    firstWorkerQueueMs: number | null;
    effectiveConcurrencyRatio: number;
  };
  collaborationAutonomy: {
    roomMessageCount: number;
    peerMessageCount: number;
    peerResolutionRate: number | null;
    circuitBreakCount: number;
    ignoredMentionRate: number;
    consensusReady: boolean | null;
    openConcernsCount: number;
    humanInterventions: number;
  };
  quality: {
    firstPassRate: number | null;
    totalFastFixRounds: number;
    reviewRejections: number;
    hasAlerts: boolean;
  };
  costEfficiency: {
    coordinationTaxPct: number;
    totalCostUsd: number;
    wastedWorkPct: number;
    promptCacheHitRate: number;
  };
  hasAlerts: boolean;
}

export interface ConsensusBadgePresentation {
  tone: "ok" | "warn" | "working";
  label: string;
  openConcernsCount: number;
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
      consensus?: {
        ready?: boolean;
        agreed_seats?: unknown[];
        working_seats?: unknown[];
        open_concerns?: Array<{
          thread_id?: unknown;
          message_id?: unknown;
          from?: unknown;
          to?: unknown[];
          body_preview?: unknown;
        }>;
      } | null;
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

  const rawConsensus = parsed.result.consensus;
  let consensus: LiveWorkerConsensus | undefined;
  if (rawConsensus && typeof rawConsensus === "object") {
    const agreedSeats = Array.isArray(rawConsensus.agreed_seats)
      ? rawConsensus.agreed_seats.filter((s): s is string => typeof s === "string" && s.trim().length > 0)
      : [];
    const workingSeats = Array.isArray(rawConsensus.working_seats)
      ? rawConsensus.working_seats.filter((s): s is string => typeof s === "string" && s.trim().length > 0)
      : [];
    const openConcerns: LiveWorkerConsensusConcern[] = [];
    if (Array.isArray(rawConsensus.open_concerns)) {
      for (const item of rawConsensus.open_concerns) {
        if (!item || typeof item !== "object") continue;
        const threadId = toNonNegativeInt(item.thread_id);
        const messageId = toNonNegativeInt(item.message_id);
        const from = typeof item.from === "string" ? item.from.trim() : "";
        const to = Array.isArray(item.to)
          ? item.to.filter((s): s is string => typeof s === "string" && s.trim().length > 0)
          : [];
        const bodyPreview = typeof item.body_preview === "string" ? item.body_preview.trim() : "";
        openConcerns.push({ threadId, messageId, from, to, bodyPreview });
      }
    }
    consensus = {
      ready: Boolean(rawConsensus.ready),
      agreedSeats,
      workingSeats,
      openConcerns,
    };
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
    ...(consensus ? { consensus } : {}),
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

/**
 * Format a compact consensus / peer-critic status badge for Quick Ask, popouts, and tray tooltips.
 */
export function formatConsensusSummaryBadge(
  consensus: LiveWorkerConsensus | null | undefined,
  locale: "zh" | "en" = "en",
): ConsensusBadgePresentation | null {
  if (!consensus) return null;
  const isZh = locale === "zh";
  const openCount = consensus.openConcerns.length;
  if (openCount > 0) {
    return {
      tone: "warn",
      label: isZh
        ? `⚠ ${openCount} 条同行质询`
        : `⚠ ${openCount} peer ${openCount === 1 ? "concern" : "concerns"}`,
      openConcernsCount: openCount,
    };
  }
  if (consensus.ready) {
    return {
      tone: "ok",
      label: isZh ? "✓ 全员共识" : "✓ Consensus Ready",
      openConcernsCount: 0,
    };
  }
  if (consensus.workingSeats.length > 0) {
    const count = consensus.workingSeats.length;
    return {
      tone: "working",
      label: isZh
        ? `${count} 席位协同中`
        : `${count} ${count === 1 ? "seat" : "seats"} working`,
      openConcernsCount: 0,
    };
  }
  return null;
}

/**
 * Lazily list Resident Specialists via `POST /api/v1/specialists/list`.
 * Strictly obeys the closed server schema (`scope`, `project_id`, `status`, `role_kind`, `manager_id`)
 * and degrades cleanly on 404 against older Looper hosts.
 */
export async function fetchResidentSpecialists(
  params: ServerAuthParams & {
    scope?: "global" | "project" | "all";
    projectId?: string;
    status?: "active" | "archived" | "all";
    roleKind?: LiveWorkerRoleKind;
    managerId?: string;
  },
): Promise<ResidentSpecialistsListResult> {
  const payload: Record<string, string> = {};
  payload.scope = params.scope ?? "all";
  payload.status = params.status ?? "active";
  if (typeof params.projectId === "string" && params.projectId.trim()) {
    payload.project_id = params.projectId.trim();
  }
  if (params.roleKind === "work" || params.roleKind === "review") {
    payload.role_kind = params.roleKind;
  }
  if (typeof params.managerId === "string" && params.managerId.trim()) {
    payload.manager_id = params.managerId.trim();
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/specialists/list`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 4000,
    pinnedSha256: params.pinnedSha256,
  });

  if (res.statusCode === 404) {
    return { supported: false, specialists: [] };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Failed to fetch resident specialists (HTTP ${res.statusCode})`);
  }

  const parsed = JSON.parse(res.body) as {
    status?: string;
    error?: { message?: string };
    result?: {
      specialists?: Array<{
        id?: unknown;
        scope?: unknown;
        project_id?: unknown;
        slug?: unknown;
        display_name?: unknown;
        role_kind?: unknown;
        role_key?: unknown;
        charter?: unknown;
        owned_paths?: unknown[];
        status?: unknown;
        archived_at?: unknown;
        direct_chat_enabled?: unknown;
        memory_version?: unknown;
        memory_updated_at?: unknown;
        has_pending_draft?: unknown;
        active_dispatch_count?: unknown;
        active_direct_chat_dispatch_id?: unknown;
        active_direct_chat_session_id?: unknown;
      }>;
    };
  };

  if (parsed.status !== "ok" || !parsed.result) {
    throw new Error(parsed.error?.message || "Server rejected resident specialists list request");
  }

  const rawList = Array.isArray(parsed.result.specialists) ? parsed.result.specialists : [];
  const specialists: ResidentSpecialistItem[] = [];
  for (const row of rawList) {
    if (!row || typeof row !== "object") continue;
    const id = typeof row.id === "string" ? row.id.trim() : "";
    if (!id) continue;
    const slug = typeof row.slug === "string" && row.slug.trim() ? row.slug.trim() : id;
    const displayName =
      typeof row.display_name === "string" && row.display_name.trim()
        ? row.display_name.trim()
        : slug;
    const isArchived =
      row.status === "archived" ||
      (typeof row.archived_at === "string" && row.archived_at.trim().length > 0);
    specialists.push({
      id,
      scope: row.scope === "project" ? "project" : "global",
      projectId: typeof row.project_id === "string" && row.project_id.trim() ? row.project_id.trim() : null,
      slug,
      displayName,
      roleKind: normalizeWorkerRoleKind(row.role_kind),
      roleKey: typeof row.role_key === "string" ? row.role_key.trim() : "",
      charter: typeof row.charter === "string" ? row.charter : "",
      ownedPaths: Array.isArray(row.owned_paths)
        ? row.owned_paths.filter((p): p is string => typeof p === "string" && p.trim().length > 0)
        : [],
      status: isArchived ? "archived" : "active",
      directChatEnabled: row.direct_chat_enabled !== false,
      memoryVersion:
        typeof row.memory_version === "number" && Number.isFinite(row.memory_version)
          ? Math.floor(row.memory_version)
          : null,
      memoryUpdatedAt:
        typeof row.memory_updated_at === "string" && row.memory_updated_at.trim()
          ? row.memory_updated_at.trim()
          : null,
      hasPendingDraft: Boolean(row.has_pending_draft),
      activeDispatchCount: toNonNegativeInt(row.active_dispatch_count),
      activeDirectChatDispatchId:
        typeof row.active_direct_chat_dispatch_id === "string" && row.active_direct_chat_dispatch_id.trim()
          ? row.active_direct_chat_dispatch_id.trim()
          : null,
      activeDirectChatSessionId:
        typeof row.active_direct_chat_session_id === "string" && row.active_direct_chat_session_id.trim()
          ? row.active_direct_chat_session_id.trim()
          : null,
    });
  }

  return { supported: true, specialists };
}

/**
 * Close a specialist direct-chat dispatch safely via `POST /api/v1/specialists/direct_chat/close`.
 * On HTTP 409 with `reason === "worktree_dirty"`, returns structured dirty files/commits so callers
 * can prompt for explicit confirmation before passing `force: true`.
 */
export async function closeSpecialistDirectChat(
  params: ServerAuthParams & { dispatchId: string; force?: boolean },
): Promise<CloseDirectChatResult> {
  const dispatchId = typeof params.dispatchId === "string" ? params.dispatchId.trim() : "";
  if (!dispatchId) {
    throw new Error("Specialist direct-chat dispatchId must not be empty");
  }
  const payload: Record<string, unknown> = { dispatch_id: dispatchId };
  if (typeof params.force === "boolean") {
    payload.force = params.force;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/specialists/direct_chat/close`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 8000,
    pinnedSha256: params.pinnedSha256,
  });

  if (res.statusCode === 409) {
    try {
      const parsedErr = JSON.parse(res.body) as {
        error?: {
          message?: string;
          details?: {
            reason?: string;
            branch?: string;
            dirty_files?: unknown[];
            unmerged_commits?: unknown[];
            worktree_path?: string;
          };
        };
      };
      const details = parsedErr.error?.details;
      if (details?.reason === "worktree_dirty") {
        return {
          ok: false,
          message: parsedErr.error?.message || "Direct-chat worktree has uncommitted changes.",
          conflict: {
            reason: "worktree_dirty",
            branch: typeof details.branch === "string" ? details.branch : "",
            dirtyFiles: Array.isArray(details.dirty_files)
              ? details.dirty_files.filter((f): f is string => typeof f === "string")
              : [],
            unmergedCommits: Array.isArray(details.unmerged_commits)
              ? details.unmerged_commits.filter((c): c is string => typeof c === "string")
              : [],
            worktreePath: typeof details.worktree_path === "string" ? details.worktree_path : "",
          },
        };
      }
    } catch {
      // Fall through to generic error below
    }
  }

  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Close direct chat failed with HTTP ${res.statusCode}: ${res.body.slice(0, 200)}`);
  }

  const parsed = JSON.parse(res.body) as {
    status?: string;
    error?: { message?: string };
    result?: { dispatch_id?: string; state?: string; worktree_removed?: boolean };
  };
  if (parsed.status !== "ok" || !parsed.result) {
    throw new Error(parsed.error?.message || "Server rejected close direct chat request");
  }
  return {
    ok: true,
    dispatchId: typeof parsed.result.dispatch_id === "string" ? parsed.result.dispatch_id : dispatchId,
    state: typeof parsed.result.state === "string" ? parsed.result.state : "released",
    worktreeRemoved: Boolean(parsed.result.worktree_removed),
  };
}

/**
 * Fetch 4-dimension collaboration scorecard for a task via `POST /api/v1/metrics/task_collaboration`.
 * Returns `null` on 404 against older servers.
 */
export async function fetchTaskCollaboration(
  params: ServerAuthParams & { taskId: string },
): Promise<TaskCollaborationScorecard | null> {
  const taskId = typeof params.taskId === "string" ? params.taskId.trim() : "";
  if (!taskId) return null;

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/metrics/task_collaboration`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify({ task_id: taskId }),
    timeoutMs: params.timeoutMs ?? 4000,
    pinnedSha256: params.pinnedSha256,
  });

  if (res.statusCode === 404) {
    return null;
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Failed to fetch task collaboration metrics (HTTP ${res.statusCode})`);
  }

  const parsed = JSON.parse(res.body) as {
    status?: string;
    error?: { message?: string };
    result?: {
      task_id?: string;
      coordinator_mode?: string;
      status?: string;
      delivery_speed?: Record<string, unknown>;
      collaboration_autonomy?: Record<string, unknown>;
      quality?: Record<string, unknown>;
      cost_efficiency?: Record<string, unknown>;
    };
  };
  if (parsed.status !== "ok" || !parsed.result) {
    throw new Error(parsed.error?.message || "Server rejected task collaboration metrics request");
  }

  const r = parsed.result;
  const ds = (r.delivery_speed && typeof r.delivery_speed === "object" ? r.delivery_speed : {}) as Record<string, unknown>;
  const ca = (r.collaboration_autonomy && typeof r.collaboration_autonomy === "object" ? r.collaboration_autonomy : {}) as Record<string, unknown>;
  const q = (r.quality && typeof r.quality === "object" ? r.quality : {}) as Record<string, unknown>;
  const ce = (r.cost_efficiency && typeof r.cost_efficiency === "object" ? r.cost_efficiency : {}) as Record<string, unknown>;

  const cs = (ca.consensus_status && typeof ca.consensus_status === "object"
    ? ca.consensus_status
    : null) as Record<string, unknown> | null;

  const circuitBreakCount = toNonNegativeInt(ca.circuit_break_count);
  const ignoredMentionRate = toFiniteRatio(ca.ignored_mention_rate);
  const reviewRejections = toNonNegativeInt(q.review_rejections);
  const hasAlerts =
    Boolean(q.has_alerts) ||
    circuitBreakCount > 0 ||
    ignoredMentionRate > 0 ||
    reviewRejections > 0;

  return {
    taskId: typeof r.task_id === "string" && r.task_id.trim() ? r.task_id.trim() : taskId,
    coordinatorMode: typeof r.coordinator_mode === "string" ? r.coordinator_mode : "planner",
    status: typeof r.status === "string" ? r.status : "",
    deliverySpeed: {
      endToEndWallClockMs: toNonNegativeInt(ds.end_to_end_wall_clock_ms),
      activeWallClockMs: toNonNegativeInt(ds.active_wall_clock_ms),
      firstWorkerQueueMs:
        typeof ds.first_worker_queue_ms === "number" && Number.isFinite(ds.first_worker_queue_ms)
          ? Math.max(0, Math.floor(ds.first_worker_queue_ms))
          : null,
      effectiveConcurrencyRatio: toFiniteRatio(ds.effective_concurrency_ratio),
    },
    collaborationAutonomy: {
      roomMessageCount: toNonNegativeInt(ca.room_message_count),
      peerMessageCount: toNonNegativeInt(ca.peer_message_count),
      peerResolutionRate:
        typeof ca.peer_resolution_rate === "number" && Number.isFinite(ca.peer_resolution_rate)
          ? ca.peer_resolution_rate
          : null,
      circuitBreakCount,
      ignoredMentionRate,
      consensusReady: typeof cs?.ready === "boolean" ? cs.ready : null,
      openConcernsCount: toNonNegativeInt(cs?.open_concerns_count),
      humanInterventions: toNonNegativeInt(ca.human_interventions),
    },
    quality: {
      firstPassRate:
        typeof q.first_pass_rate === "number" && Number.isFinite(q.first_pass_rate)
          ? q.first_pass_rate
          : null,
      totalFastFixRounds: toNonNegativeInt(q.total_fast_fix_rounds),
      reviewRejections,
      hasAlerts,
    },
    costEfficiency: {
      coordinationTaxPct: toFiniteRatio(ce.coordination_tax_pct),
      totalCostUsd: toFiniteRatio(ce.total_cost_usd),
      wastedWorkPct: toFiniteRatio(ce.wasted_work_pct),
      promptCacheHitRate: toFiniteRatio(ce.prompt_cache_hit_rate),
    },
    hasAlerts,
  };
}
