import { type ServerAuthParams, directHttpRequest } from "./local-auth";

export type BotMemoryTier =
  | "tier1_soul"
  | "tier2_hot_memory"
  | "tier3_topic"
  | "tier4_archive"
  | string;

export interface BotMemorySummary {
  botId: string;
  docKey: string;
  tier: BotMemoryTier;
  sha256: string;
  version: number;
  chars: number;
  lineCount: number;
  updatedAt: string | null;
}

export interface BotMemoryDoc extends BotMemorySummary {
  content: string;
  writers: Record<string, unknown>;
  tombstones: Array<Record<string, unknown>>;
  lastWriteAt: string | null;
}

export interface BotMemoryHistoryEntry {
  botId: string;
  docKey: string;
  version: number;
  batchId: string | null;
  prevSha256: string;
  newSha256: string;
  actor: string;
  sourceSession: string | null;
  reason: string;
  guardrailEvents: Array<Record<string, unknown>>;
  undoneAt: string | null;
  createdAt: string | null;
}

export interface BotMemoryListResult {
  supported: boolean;
  botId: string;
  mirrorDir: string;
  documents: BotMemorySummary[];
}

export interface BotMemoryGetResult {
  supported: boolean;
  exists: boolean;
  document: BotMemoryDoc | null;
  history: BotMemoryHistoryEntry[];
}

export interface BotMemoryUpdateResult {
  supported: boolean;
  document: BotMemoryDoc | null;
  guardrailEvents: Array<Record<string, unknown>>;
}

export interface BotMemoryUndoResult {
  supported: boolean;
  restoredDocuments: BotMemoryDoc[];
  undoneBatchId: string | null;
}

export interface BotMemoryTidyResult {
  supported: boolean;
  botId: string;
  dryRun: boolean;
  applied: boolean;
  batchId: string | null;
  actions: Array<Record<string, unknown>>;
  skippedActions: Array<Record<string, unknown>>;
  removedLines: number;
  totalLinesBefore: number;
  reason: string;
}

export interface BotMemoryConvergeResult {
  supported: boolean;
  migratedSpecialists: number;
  migratedLessons: number;
  migratedScratchpads: number;
  botsUpdated: string[];
}

export interface BotMemoryConflictDetails {
  reason: string;
  currentVersion: number | null;
  currentSha256: string;
  lastWriter: string | null;
}

export class BotMemoryConflictError extends Error {
  readonly statusCode = 409;
  readonly code = "conflict";
  readonly reason: string;
  readonly currentVersion: number | null;
  readonly currentSha256: string;
  readonly lastWriter: string | null;

  constructor(message: string, details: BotMemoryConflictDetails) {
    super(message);
    this.name = "BotMemoryConflictError";
    this.reason = details.reason;
    this.currentVersion = details.currentVersion;
    this.currentSha256 = details.currentSha256;
    this.lastWriter = details.lastWriter;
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

function toNonNegativeInt(raw: unknown): number {
  return typeof raw === "number" && Number.isFinite(raw) && raw >= 0 ? Math.floor(raw) : 0;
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
    const rawErr = parsed.error && typeof parsed.error === "object"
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
              rawErr.details && typeof rawErr.details === "object" && !Array.isArray(rawErr.details)
                ? (rawErr.details as Record<string, unknown>)
                : undefined,
          }
        : undefined,
    };
  } catch {
    return null;
  }
}

function isUnsupportedResponse(statusCode: number, envelope: ParsedV1Envelope | null): boolean {
  return statusCode === 404 || envelope?.error?.code === "not_found";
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
  const currentSha256 =
    typeof details.current_sha256 === "string" ? details.current_sha256 : "";
  const lastWriter = asNonEmptyString(details.last_writer);
  const reason = asNonEmptyString(details.reason) ?? "conflict";
  const message =
    envelope?.error?.message || "Bot memory was modified concurrently (version conflict)";

  throw new BotMemoryConflictError(message, {
    reason,
    currentVersion,
    currentSha256,
    lastWriter,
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

export function parseBotMemorySummary(
  raw: unknown,
  fallbackBotId = "",
): BotMemorySummary | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const docKey = asNonEmptyString(r.doc_key);
  if (!docKey) return null;
  const botId = asNonEmptyString(r.bot_id) ?? fallbackBotId;
  return {
    botId,
    docKey,
    tier: asNonEmptyString(r.tier) ?? "tier3_topic",
    sha256: typeof r.sha256 === "string" ? r.sha256 : "",
    version: toNonNegativeInt(r.version),
    chars: toNonNegativeInt(r.chars),
    lineCount: toNonNegativeInt(r.line_count),
    updatedAt: asNonEmptyString(r.updated_at),
  };
}

export function parseBotMemoryDoc(
  raw: unknown,
  fallbackBotId = "",
  fallbackDocKey = "",
): BotMemoryDoc | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const docKey = asNonEmptyString(r.doc_key) ?? fallbackDocKey;
  if (!docKey) return null;
  const botId = asNonEmptyString(r.bot_id) ?? fallbackBotId;
  return {
    botId,
    docKey,
    tier: asNonEmptyString(r.tier) ?? "tier3_topic",
    content: typeof r.content === "string" ? r.content : "",
    sha256: typeof r.sha256 === "string" ? r.sha256 : "",
    version: toNonNegativeInt(r.version),
    chars: toNonNegativeInt(r.chars),
    lineCount: toNonNegativeInt(r.line_count),
    writers: toRecord(r.writers),
    tombstones: toRecordArray(r.tombstones),
    lastWriteAt: asNonEmptyString(r.last_write_at),
    updatedAt: asNonEmptyString(r.updated_at),
  };
}

export function parseBotMemoryHistoryEntry(
  raw: unknown,
  fallbackBotId = "",
  fallbackDocKey = "",
): BotMemoryHistoryEntry | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const docKey = asNonEmptyString(r.doc_key) ?? fallbackDocKey;
  if (!docKey) return null;
  return {
    botId: asNonEmptyString(r.bot_id) ?? fallbackBotId,
    docKey,
    version: toNonNegativeInt(r.version),
    batchId: asNonEmptyString(r.batch_id),
    prevSha256: typeof r.prev_sha256 === "string" ? r.prev_sha256 : "",
    newSha256: typeof r.new_sha256 === "string" ? r.new_sha256 : "",
    actor: asNonEmptyString(r.actor) ?? "system",
    sourceSession: asNonEmptyString(r.source_session),
    reason: typeof r.reason === "string" ? r.reason : "",
    guardrailEvents: toRecordArray(r.guardrail_events),
    undoneAt: asNonEmptyString(r.undone_at),
    createdAt: asNonEmptyString(r.created_at),
  };
}

/**
 * List 4-tier operational memory documents for a Bot via `POST /api/v1/bots/memories/list`.
 * Gracefully degrades with `{ supported: false, documents: [] }` on 404 / `not_found`.
 */
export async function listBotMemories(
  params: ServerAuthParams & {
    botId: string;
    reconcileMirror?: boolean;
  },
): Promise<BotMemoryListResult> {
  const botId = asNonEmptyString(params.botId);
  if (!botId) {
    throw new Error("botId is required");
  }

  const payload: Record<string, unknown> = { bot_id: botId };
  if (typeof params.reconcileMirror === "boolean") {
    payload.reconcile_mirror = params.reconcileMirror;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/bots/memories/list`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedResponse(res.statusCode, envelope)) {
    return { supported: false, botId, mirrorDir: "", documents: [] };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("List bot memories", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected bot memories list request");
  }

  const r = envelope.result;
  const resolvedBotId = asNonEmptyString(r.bot_id) ?? botId;
  const rawDocs = Array.isArray(r.documents) ? r.documents : [];
  const documents: BotMemorySummary[] = [];
  for (const row of rawDocs) {
    const summary = parseBotMemorySummary(row, resolvedBotId);
    if (summary) documents.push(summary);
  }

  return {
    supported: true,
    botId: resolvedBotId,
    mirrorDir: typeof r.mirror_dir === "string" ? r.mirror_dir : "",
    documents,
  };
}

/**
 * Read one Bot operational memory document and its history via `POST /api/v1/bots/memories/get`.
 * Gracefully degrades with `{ supported: false, exists: false, document: null, history: [] }` on 404.
 */
export async function getBotMemory(
  params: ServerAuthParams & {
    botId: string;
    docKey: string;
    historyLimit?: number;
    reconcileMirror?: boolean;
  },
): Promise<BotMemoryGetResult> {
  const botId = asNonEmptyString(params.botId);
  const docKey = asNonEmptyString(params.docKey);
  if (!botId || !docKey) {
    throw new Error("botId and docKey are required");
  }

  const payload: Record<string, unknown> = {
    bot_id: botId,
    doc_key: docKey,
  };
  if (typeof params.historyLimit === "number" && Number.isFinite(params.historyLimit)) {
    payload.history_limit = Math.max(1, Math.min(200, Math.floor(params.historyLimit)));
  }
  if (typeof params.reconcileMirror === "boolean") {
    payload.reconcile_mirror = params.reconcileMirror;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/bots/memories/get`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedResponse(res.statusCode, envelope)) {
    return { supported: false, exists: false, document: null, history: [] };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Get bot memory", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected bot memory get request");
  }

  const r = envelope.result;
  const document = parseBotMemoryDoc(r.document, botId, docKey);
  const rawHistory = Array.isArray(r.history) ? r.history : [];
  const history: BotMemoryHistoryEntry[] = [];
  for (const row of rawHistory) {
    const entry = parseBotMemoryHistoryEntry(row, botId, docKey);
    if (entry) history.push(entry);
  }

  return {
    supported: true,
    exists: Boolean(r.exists),
    document,
    history,
  };
}

/**
 * Save a Bot operational memory document with optimistic locking via `POST /api/v1/bots/memories/update`.
 * Throws `BotMemoryConflictError` on HTTP 409 / `conflict` with structured version/SHA/writer details.
 * Gracefully degrades with `{ supported: false, document: null, guardrailEvents: [] }` on 404.
 */
export async function updateBotMemory(
  params: ServerAuthParams & {
    botId: string;
    docKey: string;
    content: string;
    expectedVersion?: number | null;
    expectedSha256?: string | null;
    reason?: string;
  },
): Promise<BotMemoryUpdateResult> {
  const botId = asNonEmptyString(params.botId);
  const docKey = asNonEmptyString(params.docKey);
  if (!botId || !docKey) {
    throw new Error("botId and docKey are required");
  }
  if (typeof params.content !== "string") {
    throw new Error("content must be a string");
  }

  const payload: Record<string, unknown> = {
    bot_id: botId,
    doc_key: docKey,
    content: params.content,
  };
  if (params.expectedVersion !== undefined) {
    if (params.expectedVersion === null) {
      payload.expected_version = null;
    } else if (typeof params.expectedVersion === "number" && Number.isFinite(params.expectedVersion)) {
      payload.expected_version = Math.floor(params.expectedVersion);
    }
  }
  if (params.expectedSha256 !== undefined) {
    payload.expected_sha256 = params.expectedSha256;
  }
  if (typeof params.reason === "string" && params.reason.trim().length > 0) {
    payload.reason = params.reason.trim();
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/bots/memories/update`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 8000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedResponse(res.statusCode, envelope)) {
    return { supported: false, document: null, guardrailEvents: [] };
  }
  throwIfConflict(res.statusCode, envelope);
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Update bot memory", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected bot memory update request");
  }

  const r = envelope.result;
  return {
    supported: true,
    document: parseBotMemoryDoc(r.document, botId, docKey),
    guardrailEvents: toRecordArray(r.guardrail_events),
  };
}

/**
 * Undo a single Bot memory revision or multi-document Tidy-up batch via `POST /api/v1/bots/memories/undo`.
 * Gracefully degrades with `{ supported: false, restoredDocuments: [], undoneBatchId: null }` on 404.
 */
export async function undoBotMemory(
  params: ServerAuthParams & {
    botId: string;
    docKey?: string;
    targetVersion?: number;
    batchId?: string;
    reason?: string;
  },
): Promise<BotMemoryUndoResult> {
  const botId = asNonEmptyString(params.botId);
  if (!botId) {
    throw new Error("botId is required");
  }

  const payload: Record<string, unknown> = { bot_id: botId };
  const docKey = asNonEmptyString(params.docKey);
  if (docKey) {
    payload.doc_key = docKey;
  }
  if (params.targetVersion !== undefined) {
    if (
      typeof params.targetVersion !== "number" ||
      !Number.isFinite(params.targetVersion) ||
      Math.floor(params.targetVersion) < 1
    ) {
      throw new Error("targetVersion must be an integer >= 1");
    }
    payload.target_version = Math.floor(params.targetVersion);
  }
  const batchId = asNonEmptyString(params.batchId);
  if (batchId) {
    payload.batch_id = batchId;
  }
  if (typeof params.reason === "string" && params.reason.trim().length > 0) {
    payload.reason = params.reason.trim();
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/bots/memories/undo`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 8000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedResponse(res.statusCode, envelope)) {
    return { supported: false, restoredDocuments: [], undoneBatchId: null };
  }
  throwIfConflict(res.statusCode, envelope);
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Undo bot memory", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected bot memory undo request");
  }

  const r = envelope.result;
  const rawRestored = Array.isArray(r.restored_documents) ? r.restored_documents : [];
  const restoredDocuments: BotMemoryDoc[] = [];
  for (const row of rawRestored) {
    const doc = parseBotMemoryDoc(row, botId);
    if (doc) restoredDocuments.push(doc);
  }

  return {
    supported: true,
    restoredDocuments,
    undoneBatchId: asNonEmptyString(r.undone_batch_id),
  };
}

/**
 * Preview or apply a lossless Tidy-up pass for a Bot's MEMORY.md via `POST /api/v1/bots/memories/tidy`.
 * Defaults `dryRun` to `true` for safe preview. Gracefully degrades with `supported: false` on 404.
 */
export async function runBotMemoryTidy(
  params: ServerAuthParams & {
    botId: string;
    dryRun?: boolean;
    force?: boolean;
  },
): Promise<BotMemoryTidyResult> {
  const botId = asNonEmptyString(params.botId);
  if (!botId) {
    throw new Error("botId is required");
  }

  const dryRun = params.dryRun ?? true;
  const payload: Record<string, unknown> = {
    bot_id: botId,
    dry_run: Boolean(dryRun),
  };
  if (typeof params.force === "boolean") {
    payload.force = params.force;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/bots/memories/tidy`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 30_000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedResponse(res.statusCode, envelope)) {
    return {
      supported: false,
      botId,
      dryRun: Boolean(dryRun),
      applied: false,
      batchId: null,
      actions: [],
      skippedActions: [],
      removedLines: 0,
      totalLinesBefore: 0,
      reason: "",
    };
  }
  throwIfConflict(res.statusCode, envelope);
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Tidy bot memory", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected bot memory tidy request");
  }

  const r = envelope.result;
  return {
    supported: true,
    botId: asNonEmptyString(r.bot_id) ?? botId,
    dryRun: typeof r.dry_run === "boolean" ? r.dry_run : Boolean(dryRun),
    applied: Boolean(r.applied),
    batchId: asNonEmptyString(r.batch_id),
    actions: toRecordArray(r.actions),
    skippedActions: toRecordArray(r.skipped_actions),
    removedLines: toNonNegativeInt(r.removed_lines),
    totalLinesBefore: toNonNegativeInt(r.total_lines_before),
    reason: typeof r.reason === "string" ? r.reason : "",
  };
}

/**
 * Idempotently converge legacy specialist_memories, memory_lessons, and scratchpad entries
 * into per-Bot operational memory via `POST /api/v1/bots/memories/converge`.
 * Gracefully degrades with `supported: false` on 404.
 */
export async function convergeBotMemories(
  params: ServerAuthParams & {
    botId?: string;
  },
): Promise<BotMemoryConvergeResult> {
  const payload: Record<string, unknown> = {};
  const botId = asNonEmptyString(params.botId);
  if (botId) {
    payload.bot_id = botId;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/bots/memories/converge`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 15_000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedResponse(res.statusCode, envelope)) {
    return {
      supported: false,
      migratedSpecialists: 0,
      migratedLessons: 0,
      migratedScratchpads: 0,
      botsUpdated: [],
    };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Converge bot memories", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected bot memories converge request");
  }

  const r = envelope.result;
  return {
    supported: true,
    migratedSpecialists: toNonNegativeInt(r.migrated_specialists),
    migratedLessons: toNonNegativeInt(r.migrated_lessons),
    migratedScratchpads: toNonNegativeInt(r.migrated_scratchpads),
    botsUpdated: Array.isArray(r.bots_updated)
      ? r.bots_updated.filter((id): id is string => typeof id === "string" && id.trim().length > 0)
      : [],
  };
}
