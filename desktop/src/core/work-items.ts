import { type ServerAuthParams, directHttpRequest } from "./local-auth";

export type WorkItemStatus =
  | "planned"
  | "in_progress"
  | "waiting"
  | "needs_you"
  | "done"
  | "cancelled";

export type WorkItemPriority = "low" | "normal" | "high" | "urgent";

export type WorkItemVia =
  | "dashboard"
  | "lark"
  | "telegram"
  | "cli"
  | "api"
  | "desktop"
  | "ios"
  | "system";

export type WorkItemWakeSourceKind = "automation" | "watch" | "webhook" | "timer";

export interface WorkItemAskOption {
  key: string;
  label: string;
  description: string | null;
}

export interface WorkItemAsk {
  id: string;
  question: string;
  options: WorkItemAskOption[];
  recommendedIndex: number | null;
  multiSelect: boolean;
  allowFreeText: boolean;
}

export interface WorkItemAnswerInput {
  askId: string;
  selected?: string[] | string | null;
  freeText?: string | null;
}

export interface WorkItem {
  itemId: string;
  title: string;
  summary: string;
  status: WorkItemStatus;
  priority: WorkItemPriority;
  managerId: string;
  projectId: string | null;
  sessionKey: string | null;
  workerDispatchId: string | null;
  sourceKind: string | null;
  sourceRef: string | null;
  asks: WorkItemAsk[];
  answers: Array<Record<string, unknown>>;
  needsYouSince: string | null;
  wakeSourceKind: string | null;
  wakeSourceId: string | null;
  wakeAt: string | null;
  wakeReason: string;
  wakeFiredAt: string | null;
  version: number;
  createdBy: string;
  createdAt: string | null;
  updatedAt: string | null;
  closedAt: string | null;
}

export interface WorkItemEvent {
  eventId: number;
  itemId: string;
  eventType: string;
  actorKind: string;
  actorId: string;
  via: string;
  fromStatus: string | null;
  toStatus: string | null;
  payload: Record<string, unknown>;
  createdAt: string | null;
}

export interface WorkItemLink {
  linkId: number;
  itemId: string;
  targetKind: string;
  targetRef: string;
  relation: string;
  metadata: Record<string, unknown>;
  createdAt: string | null;
}

export interface WorkItemListResult {
  supported: boolean;
  items: WorkItem[];
  total: number;
  nextCursor: string | null;
}

export interface WorkItemGetResult {
  supported: boolean;
  item: WorkItem | null;
  events: WorkItemEvent[];
  links: WorkItemLink[];
}

export interface WorkItemMutationResult {
  supported: boolean;
  item: WorkItem | null;
  event: WorkItemEvent | null;
}

export interface WorkItemAnswerResult extends WorkItemMutationResult {
  woke: boolean;
}

export interface WorkItemConflictDetails {
  reason: string;
  currentVersion: number | null;
  currentStatus: string | null;
}

export class WorkItemConflictError extends Error {
  readonly statusCode = 409;
  readonly code = "conflict";
  readonly reason: string;
  readonly currentVersion: number | null;
  readonly currentStatus: string | null;

  constructor(message: string, details: WorkItemConflictDetails) {
    super(message);
    this.name = "WorkItemConflictError";
    this.reason = details.reason;
    this.currentVersion = details.currentVersion;
    this.currentStatus = details.currentStatus;
  }
}

interface ParsedV1Envelope {
  ok: boolean;
  result?: Record<string, unknown>;
  error?: {
    code?: string;
    message?: string;
    details?: Record<string, unknown>;
  };
}

function asNonEmptyString(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function toNonNegativeInt(raw: unknown, fallback = 0): number {
  return typeof raw === "number" && Number.isFinite(raw) && raw >= 0
    ? Math.floor(raw)
    : fallback;
}

function toRecord(raw: unknown): Record<string, unknown> {
  return raw && typeof raw === "object" && !Array.isArray(raw)
    ? (raw as Record<string, unknown>)
    : {};
}

function toRecordArray(raw: unknown): Array<Record<string, unknown>> {
  if (!Array.isArray(raw)) return [];
  return raw.filter(
    (item): item is Record<string, unknown> =>
      Boolean(item) && typeof item === "object" && !Array.isArray(item),
  );
}

function normalizeStatus(raw: unknown): WorkItemStatus {
  if (
    raw === "planned" ||
    raw === "in_progress" ||
    raw === "waiting" ||
    raw === "needs_you" ||
    raw === "done" ||
    raw === "cancelled"
  ) {
    return raw;
  }
  return "planned";
}

function normalizePriority(raw: unknown): WorkItemPriority {
  if (raw === "low" || raw === "normal" || raw === "high" || raw === "urgent") {
    return raw;
  }
  return "normal";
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

function parseV1Envelope(rawBody: string): ParsedV1Envelope | null {
  if (!rawBody || !rawBody.trim()) return null;
  try {
    const parsed = JSON.parse(rawBody) as {
      status?: unknown;
      ok?: unknown;
      result?: unknown;
      error?: unknown;
    };
    if (!parsed || typeof parsed !== "object") return null;
    const isOk = parsed.status === "ok" || parsed.ok === true;
    const rawErr =
      parsed.error && typeof parsed.error === "object"
        ? (parsed.error as Record<string, unknown>)
        : null;
    return {
      ok: isOk,
      result:
        parsed.result && typeof parsed.result === "object" && !Array.isArray(parsed.result)
          ? (parsed.result as Record<string, unknown>)
          : undefined,
      error: rawErr
        ? {
            code: asNonEmptyString(rawErr.code) ?? undefined,
            message: asNonEmptyString(rawErr.message) ?? undefined,
            details:
              rawErr.details &&
              typeof rawErr.details === "object" &&
              !Array.isArray(rawErr.details)
                ? (rawErr.details as Record<string, unknown>)
                : undefined,
          }
        : undefined,
    };
  } catch {
    return null;
  }
}

function isUnsupportedOrDisabled(statusCode: number, envelope: ParsedV1Envelope | null): boolean {
  return (
    statusCode === 403 ||
    statusCode === 404 ||
    envelope?.error?.code === "not_found" ||
    envelope?.error?.code === "forbidden"
  );
}

function throwIfConflict(statusCode: number, envelope: ParsedV1Envelope | null): void {
  if (statusCode !== 409 && envelope?.error?.code !== "conflict") {
    return;
  }
  const details = toRecord(envelope?.error?.details);
  const currentVersion =
    typeof details.current_version === "number" && Number.isFinite(details.current_version)
      ? Math.floor(details.current_version)
      : null;
  const currentStatus = asNonEmptyString(details.state) ?? asNonEmptyString(details.current_status);
  const reason = asNonEmptyString(details.reason) ?? "conflict";
  const message =
    envelope?.error?.message || "Work item was modified concurrently (version conflict)";

  throw new WorkItemConflictError(message, {
    reason,
    currentVersion,
    currentStatus,
  });
}

function formatHttpFailure(
  actionLabel: string,
  statusCode: number,
  body: string,
  envelope: ParsedV1Envelope | null,
): Error {
  const detail = envelope?.error?.message || body.slice(0, 200) || "unknown error";
  return new Error(`${actionLabel} failed (HTTP ${statusCode}): ${detail}`);
}

export function parseWorkItemAsk(raw: unknown): WorkItemAsk | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const id = asNonEmptyString(r.id);
  const question = asNonEmptyString(r.question);
  if (!id || !question) return null;

  const rawOptions = Array.isArray(r.options) ? r.options : [];
  const options: WorkItemAskOption[] = [];
  for (const opt of rawOptions) {
    if (!opt || typeof opt !== "object" || Array.isArray(opt)) continue;
    const o = opt as Record<string, unknown>;
    const key = asNonEmptyString(o.key);
    const label = asNonEmptyString(o.label);
    if (!key || !label) continue;
    options.push({
      key,
      label,
      description: asNonEmptyString(o.description),
    });
  }

  const rec =
    typeof r.recommended_index === "number" &&
    Number.isFinite(r.recommended_index) &&
    r.recommended_index >= 0 &&
    r.recommended_index < options.length
      ? Math.floor(r.recommended_index)
      : null;

  return {
    id,
    question,
    options,
    recommendedIndex: rec,
    multiSelect: Boolean(r.multi_select),
    allowFreeText: typeof r.allow_free_text === "boolean" ? r.allow_free_text : true,
  };
}

export function parseWorkItem(raw: unknown): WorkItem | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const itemId = asNonEmptyString(r.item_id);
  const title = asNonEmptyString(r.title);
  if (!itemId || !title) return null;

  const rawAsks = Array.isArray(r.asks) ? r.asks : [];
  const asks: WorkItemAsk[] = [];
  for (const row of rawAsks) {
    const parsed = parseWorkItemAsk(row);
    if (parsed) asks.push(parsed);
  }

  return {
    itemId,
    title,
    summary: typeof r.summary === "string" ? r.summary : "",
    status: normalizeStatus(r.status),
    priority: normalizePriority(r.priority),
    managerId: asNonEmptyString(r.manager_id) ?? "manager",
    projectId: asNonEmptyString(r.project_id),
    sessionKey: asNonEmptyString(r.session_key),
    workerDispatchId: asNonEmptyString(r.worker_dispatch_id),
    sourceKind: asNonEmptyString(r.source_kind),
    sourceRef: asNonEmptyString(r.source_ref),
    asks,
    answers: toRecordArray(r.answers),
    needsYouSince: asNonEmptyString(r.needs_you_since),
    wakeSourceKind: asNonEmptyString(r.wake_source_kind),
    wakeSourceId: asNonEmptyString(r.wake_source_id),
    wakeAt: asNonEmptyString(r.wake_at),
    wakeReason: typeof r.wake_reason === "string" ? r.wake_reason : "",
    wakeFiredAt: asNonEmptyString(r.wake_fired_at),
    version: Math.max(1, toNonNegativeInt(r.version, 1)),
    createdBy: asNonEmptyString(r.created_by) ?? "system",
    createdAt: asNonEmptyString(r.created_at),
    updatedAt: asNonEmptyString(r.updated_at),
    closedAt: asNonEmptyString(r.closed_at),
  };
}

export function parseWorkItemEvent(raw: unknown): WorkItemEvent | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const itemId = asNonEmptyString(r.item_id);
  const eventType = asNonEmptyString(r.event_type);
  if (!itemId || !eventType) return null;
  return {
    eventId: toNonNegativeInt(r.event_id),
    itemId,
    eventType,
    actorKind: asNonEmptyString(r.actor_kind) ?? "system",
    actorId: typeof r.actor_id === "string" ? r.actor_id : "",
    via: asNonEmptyString(r.via) ?? "api",
    fromStatus: asNonEmptyString(r.from_status),
    toStatus: asNonEmptyString(r.to_status),
    payload: toRecord(r.payload),
    createdAt: asNonEmptyString(r.created_at),
  };
}

export function parseWorkItemLink(raw: unknown): WorkItemLink | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const itemId = asNonEmptyString(r.item_id);
  const targetKind = asNonEmptyString(r.target_kind);
  const targetRef = asNonEmptyString(r.target_ref);
  if (!itemId || !targetKind || !targetRef) return null;
  return {
    linkId: toNonNegativeInt(r.link_id),
    itemId,
    targetKind,
    targetRef,
    relation: asNonEmptyString(r.relation) ?? "related",
    metadata: toRecord(r.metadata),
    createdAt: asNonEmptyString(r.created_at),
  };
}

export function buildWorkItemRouteHash(
  item: Pick<WorkItem, "itemId" | "managerId" | "sourceKind" | "sourceRef">,
): string {
  if (item.sourceKind === "user_gate" && item.sourceRef) {
    return `#gates`;
  }
  return `#work?work_item=${encodeURIComponent(item.itemId)}`;
}

/**
 * List unified Work Items via `POST /api/v1/work_items/list`.
 * Gracefully degrades with `{ supported: false, items: [], total: 0, nextCursor: null }` on 403/404.
 */
export async function listWorkItems(
  params: ServerAuthParams & {
    status?: WorkItemStatus[];
    managerId?: string | null;
    projectId?: string | null;
    needsYouOnly?: boolean;
    limit?: number;
    cursor?: string | null;
  },
): Promise<WorkItemListResult> {
  const payload: Record<string, unknown> = {};
  if (Array.isArray(params.status) && params.status.length > 0) {
    payload.status = params.status;
  }
  if (params.managerId !== undefined) {
    payload.manager_id = params.managerId;
  }
  if (params.projectId !== undefined) {
    payload.project_id = params.projectId;
  }
  if (typeof params.needsYouOnly === "boolean") {
    payload.needs_you_only = params.needsYouOnly;
  }
  if (typeof params.limit === "number" && Number.isFinite(params.limit)) {
    payload.limit = Math.max(1, Math.min(100, Math.floor(params.limit)));
  }
  if (params.cursor !== undefined) {
    payload.cursor = params.cursor;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/work_items/list`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, items: [], total: 0, nextCursor: null };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("List work items", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected work items list request");
  }

  const r = envelope.result;
  const rawItems = Array.isArray(r.items) ? r.items : [];
  const items: WorkItem[] = [];
  for (const row of rawItems) {
    const parsed = parseWorkItem(row);
    if (parsed) items.push(parsed);
  }
  return {
    supported: true,
    items,
    total: toNonNegativeInt(r.total, items.length),
    nextCursor: asNonEmptyString(r.next_cursor),
  };
}

/**
 * Fetch a single Work Item by ID via `POST /api/v1/work_items/get`.
 * Gracefully degrades with `{ supported: false, item: null, events: [], links: [] }` on 403/404.
 */
export async function getWorkItem(
  params: ServerAuthParams & {
    itemId: string;
    includeEvents?: boolean;
    includeLinks?: boolean;
  },
): Promise<WorkItemGetResult> {
  const itemId = asNonEmptyString(params.itemId);
  if (!itemId) {
    throw new Error("itemId is required");
  }
  const payload: Record<string, unknown> = { item_id: itemId };
  if (typeof params.includeEvents === "boolean") {
    payload.include_events = params.includeEvents;
  }
  if (typeof params.includeLinks === "boolean") {
    payload.include_links = params.includeLinks;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/work_items/get`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, item: null, events: [], links: [] };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Get work item", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected work item get request");
  }

  const r = envelope.result;
  const events: WorkItemEvent[] = [];
  for (const row of Array.isArray(r.events) ? r.events : []) {
    const parsed = parseWorkItemEvent(row);
    if (parsed) events.push(parsed);
  }
  const links: WorkItemLink[] = [];
  for (const row of Array.isArray(r.links) ? r.links : []) {
    const parsed = parseWorkItemLink(row);
    if (parsed) links.push(parsed);
  }

  return {
    supported: true,
    item: parseWorkItem(r.item),
    events,
    links,
  };
}

/**
 * Submit human answers to a Needs You Work Item via `POST /api/v1/work_items/answer`.
 * Throws `WorkItemConflictError` on HTTP 409 / `conflict` (optimistic lock mismatch or invalid state).
 * Gracefully degrades with `{ supported: false, item: null, event: null, woke: false }` on 403/404.
 */
export async function answerWorkItem(
  params: ServerAuthParams & {
    itemId: string;
    answers: WorkItemAnswerInput[];
    expectedVersion?: number | null;
    nextStatus?: "in_progress" | "done" | "cancelled";
    via?: WorkItemVia;
  },
): Promise<WorkItemAnswerResult> {
  const itemId = asNonEmptyString(params.itemId);
  if (!itemId) {
    throw new Error("itemId is required");
  }
  if (!Array.isArray(params.answers) || params.answers.length === 0) {
    throw new Error("answers must be a non-empty array");
  }

  const serializedAnswers = params.answers.map((ans) => {
    const askId = asNonEmptyString(ans.askId);
    if (!askId) {
      throw new Error("Each answer requires a non-empty askId");
    }
    const entry: Record<string, unknown> = { ask_id: askId };
    if (ans.selected !== undefined) {
      entry.selected = ans.selected;
    }
    if (ans.freeText !== undefined) {
      entry.free_text = ans.freeText;
    }
    return entry;
  });

  const payload: Record<string, unknown> = {
    item_id: itemId,
    answers: serializedAnswers,
    via: params.via ?? "desktop",
  };
  if (params.expectedVersion !== undefined) {
    payload.expected_version =
      params.expectedVersion === null ? null : Math.floor(params.expectedVersion);
  }
  if (params.nextStatus) {
    payload.next_status = params.nextStatus;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/work_items/answer`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 8000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, item: null, event: null, woke: false };
  }
  throwIfConflict(res.statusCode, envelope);
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Answer work item", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected work item answer request");
  }

  const r = envelope.result;
  return {
    supported: true,
    item: parseWorkItem(r.item),
    event: parseWorkItemEvent(r.event),
    woke: Boolean(r.woke),
  };
}

/**
 * Transition a Work Item's status via `POST /api/v1/work_items/set_status`.
 * Throws `WorkItemConflictError` on 409 / `conflict`, degrades with `supported: false` on 403/404.
 */
export async function setWorkItemStatus(
  params: ServerAuthParams & {
    itemId: string;
    status: WorkItemStatus;
    expectedVersion?: number | null;
    wakeSourceKind?: WorkItemWakeSourceKind | null;
    wakeSourceId?: string | null;
    wakeAt?: string | null;
    wakeReason?: string;
    note?: string;
    reopen?: boolean;
  },
): Promise<WorkItemMutationResult> {
  const itemId = asNonEmptyString(params.itemId);
  if (!itemId) {
    throw new Error("itemId is required");
  }
  const payload: Record<string, unknown> = {
    item_id: itemId,
    status: params.status,
  };
  if (params.expectedVersion !== undefined) {
    payload.expected_version =
      params.expectedVersion === null ? null : Math.floor(params.expectedVersion);
  }
  if (params.wakeSourceKind !== undefined) {
    payload.wake_source_kind = params.wakeSourceKind;
  }
  if (params.wakeSourceId !== undefined) {
    payload.wake_source_id = params.wakeSourceId;
  }
  if (params.wakeAt !== undefined) {
    payload.wake_at = params.wakeAt;
  }
  if (typeof params.wakeReason === "string") {
    payload.wake_reason = params.wakeReason;
  }
  if (typeof params.note === "string") {
    payload.note = params.note;
  }
  if (typeof params.reopen === "boolean") {
    payload.reopen = params.reopen;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/work_items/set_status`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 8000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, item: null, event: null };
  }
  throwIfConflict(res.statusCode, envelope);
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Set work item status", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected work item status update");
  }

  const r = envelope.result;
  return {
    supported: true,
    item: parseWorkItem(r.item),
    event: parseWorkItemEvent(r.event),
  };
}

/**
 * Mark a Work Item as done via `POST /api/v1/work_items/done`.
 * Throws `WorkItemConflictError` on 409 / `conflict`, degrades with `supported: false` on 403/404.
 */
export async function doneWorkItem(
  params: ServerAuthParams & {
    itemId: string;
    expectedVersion?: number | null;
    resolution?: string;
  },
): Promise<WorkItemMutationResult> {
  const itemId = asNonEmptyString(params.itemId);
  if (!itemId) {
    throw new Error("itemId is required");
  }
  const payload: Record<string, unknown> = { item_id: itemId };
  if (params.expectedVersion !== undefined) {
    payload.expected_version =
      params.expectedVersion === null ? null : Math.floor(params.expectedVersion);
  }
  if (typeof params.resolution === "string" && params.resolution.trim().length > 0) {
    payload.resolution = params.resolution.trim();
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/work_items/done`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 8000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, item: null, event: null };
  }
  throwIfConflict(res.statusCode, envelope);
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Complete work item", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected work item done request");
  }

  const r = envelope.result;
  return {
    supported: true,
    item: parseWorkItem(r.item),
    event: parseWorkItemEvent(r.event),
  };
}

/**
 * Cancel a Work Item via `POST /api/v1/work_items/cancel`.
 * Throws `WorkItemConflictError` on 409 / `conflict`, degrades with `supported: false` on 403/404.
 */
export async function cancelWorkItem(
  params: ServerAuthParams & {
    itemId: string;
    expectedVersion?: number | null;
    reason?: string;
  },
): Promise<WorkItemMutationResult> {
  const itemId = asNonEmptyString(params.itemId);
  if (!itemId) {
    throw new Error("itemId is required");
  }
  const payload: Record<string, unknown> = { item_id: itemId };
  if (params.expectedVersion !== undefined) {
    payload.expected_version =
      params.expectedVersion === null ? null : Math.floor(params.expectedVersion);
  }
  if (typeof params.reason === "string" && params.reason.trim().length > 0) {
    payload.reason = params.reason.trim();
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/work_items/cancel`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 8000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, item: null, event: null };
  }
  throwIfConflict(res.statusCode, envelope);
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Cancel work item", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected work item cancel request");
  }

  const r = envelope.result;
  return {
    supported: true,
    item: parseWorkItem(r.item),
    event: parseWorkItemEvent(r.event),
  };
}
