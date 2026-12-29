import type { IpcMain, WebContents } from "electron";
import { type ServerAuthParams, directHttpRequest } from "../core/local-auth";

export type BotMailThreadKind = "question" | "handoff";
export type BotMailThreadStatus =
  | "open"
  | "answered"
  | "accepted"
  | "closed"
  | "circuit_broken";
export type BotMailMessageKind = "question" | "handoff" | "reply";
export type BotGroupRoomStatus = "active" | "archived";
export type BotGroupRoomRole = "coordinator" | "member" | "observer";

export interface BotMailSettings {
  supported: boolean;
  enabled: boolean;
  maxHops: number;
}

export interface BotRoomSettings {
  supported: boolean;
  enabled: boolean;
  defaultMaxWakesPerMessage: number;
  defaultMaxAutoRounds: number;
}

export interface BotDirectoryEntry {
  id: string;
  name: string;
  description: string;
  routingHint: string;
  scope: string;
  aliases: string[];
}

export interface BotMailThread {
  threadId: string;
  subject: string;
  kind: BotMailThreadKind;
  status: BotMailThreadStatus;
  initiatorBotId: string;
  currentOwnerBotId: string;
  workItemId: string | null;
  targetHostId: string | null;
  hopCount: number;
  maxHops: number;
  circuitBreakReason: string | null;
  createdAt: string | null;
  updatedAt: string | null;
  closedAt: string | null;
}

export interface BotMailMessage {
  messageId: string;
  threadId: string;
  parentMessageId: string | null;
  fromBotId: string;
  toBotId: string;
  messageKind: BotMailMessageKind;
  callerTier: string;
  body: string;
  hopNo: number;
  targetHostId: string | null;
  wakesTarget: boolean;
  wakeSuppressedReason: string | null;
  readAt: string | null;
  createdAt: string | null;
}

export interface BotGroupRoom {
  roomId: string;
  name: string;
  topic: string;
  status: BotGroupRoomStatus;
  workItemId: string | null;
  targetHostId: string | null;
  maxWakesPerMessage: number;
  maxAutoRounds: number;
  autoRoundCount: number;
  createdBy: string;
  createdAt: string | null;
  updatedAt: string | null;
  archivedAt: string | null;
}

export interface BotGroupRoomMember {
  roomId: string;
  botId: string;
  name: string;
  role: BotGroupRoomRole;
  muted: boolean;
  enabled: boolean;
  joinedAt: string | null;
}

export interface BotGroupRoomMessage {
  messageId: string;
  roomId: string;
  senderKind: "operator" | "bot" | "system";
  senderId: string;
  body: string;
  mentions: string[];
  wokenBots: string[];
  suppressedBots: string[];
  wakeSuppressedReason: string | null;
  replyToMessageId: string | null;
  roundNo: number;
  createdAt: string | null;
}

export interface BotCollabSummaryResult {
  ok: boolean;
  mailSupported: boolean;
  mailEnabled: boolean;
  roomsSupported: boolean;
  roomsEnabled: boolean;
  openMailCount: number;
  pendingHandoffCount: number;
  circuitBrokenCount: number;
  threads: BotMailThread[];
  rooms: BotGroupRoom[];
  error?: string;
}

export interface BotDirectoryListResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  bots: BotDirectoryEntry[];
  total: number;
  error?: string;
}

export interface BotMailThreadsListResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  threads: BotMailThread[];
  nextCursor: string | null;
  error?: string;
}

export interface BotMailThreadGetResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  thread: BotMailThread | null;
  messages: BotMailMessage[];
  error?: string;
}

export interface BotMailSendInput {
  fromBotId: string;
  toBotId: string;
  kind: BotMailThreadKind;
  subject: string;
  body: string;
  workItemId?: string | null;
  targetHostId?: string | null;
  idempotencyKey?: string | null;
}

export interface BotMailSendResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  thread: BotMailThread | null;
  message: BotMailMessage | null;
  deduplicated: boolean;
  error?: string;
  errorCode?: string;
  reason?: string;
}

export interface BotMailReplyInput {
  messageId: string;
  fromBotId: string;
  body: string;
  idempotencyKey?: string | null;
}

export interface BotMailReplyResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  thread: BotMailThread | null;
  message: BotMailMessage | null;
  deduplicated: boolean;
  error?: string;
  errorCode?: string;
  reason?: string;
}

export interface BotMailCloseResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  thread: BotMailThread | null;
  error?: string;
}

export interface BotRoomsListResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  rooms: BotGroupRoom[];
  error?: string;
}

export interface BotRoomGetResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  room: BotGroupRoom | null;
  members: BotGroupRoomMember[];
  messages: BotGroupRoomMessage[];
  error?: string;
}

export interface BotRoomPostInput {
  roomId: string;
  body: string;
  replyToMessageId?: string | null;
  idempotencyKey?: string | null;
}

export interface BotRoomPostResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  message: BotGroupRoomMessage | null;
  wokenBots: string[];
  suppressedBots: string[];
  error?: string;
  errorCode?: string;
  reason?: string;
}

interface RawEnvelopeError {
  code?: unknown;
  message?: unknown;
  reason?: unknown;
  details?: Record<string, unknown>;
}

interface ParsedEnvelope {
  status?: unknown;
  result?: Record<string, unknown>;
  error?: RawEnvelopeError;
}

function buildHeaders(auth: ServerAuthParams): Record<string, string> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (auth.bearerToken && auth.bearerToken.trim()) {
    headers.Authorization = `Bearer ${auth.bearerToken.trim()}`;
  } else if (auth.cookieHeader && auth.cookieHeader.trim()) {
    headers.Cookie = auth.cookieHeader.trim();
  }
  return headers;
}

function asRecord(val: unknown): Record<string, unknown> {
  return val && typeof val === "object" && !Array.isArray(val)
    ? (val as Record<string, unknown>)
    : {};
}

function asString(val: unknown, fallback = ""): string {
  return typeof val === "string" ? val.trim() : fallback;
}

function asNullableString(val: unknown): string | null {
  if (typeof val !== "string") return null;
  const trimmed = val.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function asInt(val: unknown, fallback = 0): number {
  return typeof val === "number" && Number.isFinite(val) ? Math.floor(val) : fallback;
}

function asStringArray(val: unknown): string[] {
  if (!Array.isArray(val)) return [];
  return val
    .filter((item): item is string => typeof item === "string" && item.trim().length > 0)
    .map((item) => item.trim());
}

function parseEnvelope(rawBody: string): ParsedEnvelope | null {
  if (!rawBody || !rawBody.trim()) return null;
  try {
    const parsed = JSON.parse(rawBody) as unknown;
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as ParsedEnvelope;
    }
    return null;
  } catch {
    return null;
  }
}

function extractErrorInfo(
  statusCode: number,
  envelope: ParsedEnvelope | null,
  rawBody: string,
): { code: string; reason: string; message: string; isUnsupported: boolean; isDisabled: boolean } {
  const errObj = asRecord(envelope?.error);
  const details = asRecord(errObj.details);
  const code = asString(errObj.code);
  const reason = asString(errObj.reason) || asString(details.reason);
  const message =
    asString(errObj.message) ||
    (rawBody ? rawBody.slice(0, 180) : `HTTP ${statusCode}`);
  const isUnsupported = statusCode === 404 || statusCode === 405 || statusCode === 501;
  const isDisabled =
    statusCode === 403 &&
    (reason === "feature_disabled" ||
      code === "FEATURE_DISABLED" ||
      message.toLowerCase().includes("feature_disabled") ||
      message.toLowerCase().includes("disabled"));
  return { code, reason, message, isUnsupported, isDisabled };
}

function parseBotDirectoryEntry(raw: unknown): BotDirectoryEntry | null {
  const r = asRecord(raw);
  const id = asString(r.id);
  if (!id) return null;
  return {
    id,
    name: asString(r.name) || id,
    description: asString(r.description),
    routingHint: asString(r.routing_hint),
    scope: asString(r.scope),
    aliases: asStringArray(r.aliases),
  };
}

function parseBotMailThread(raw: unknown): BotMailThread | null {
  const r = asRecord(raw);
  const threadId = asString(r.thread_id);
  if (!threadId) return null;
  const rawKind = asString(r.kind);
  const kind: BotMailThreadKind = rawKind === "handoff" ? "handoff" : "question";
  const rawStatus = asString(r.status);
  const status: BotMailThreadStatus =
    rawStatus === "answered" ||
    rawStatus === "accepted" ||
    rawStatus === "closed" ||
    rawStatus === "circuit_broken"
      ? rawStatus
      : "open";
  return {
    threadId,
    subject: asString(r.subject) || threadId,
    kind,
    status,
    initiatorBotId: asString(r.initiator_bot_id),
    currentOwnerBotId: asString(r.current_owner_bot_id),
    workItemId: asNullableString(r.work_item_id),
    targetHostId: asNullableString(r.target_host_id),
    hopCount: Math.max(0, asInt(r.hop_count, 1)),
    maxHops: Math.max(1, asInt(r.max_hops, 3)),
    circuitBreakReason: asNullableString(r.circuit_break_reason),
    createdAt: asNullableString(r.created_at),
    updatedAt: asNullableString(r.updated_at),
    closedAt: asNullableString(r.closed_at),
  };
}

function parseBotMailMessage(raw: unknown): BotMailMessage | null {
  const r = asRecord(raw);
  const messageId = asString(r.message_id);
  if (!messageId) return null;
  const rawKind = asString(r.message_kind);
  const messageKind: BotMailMessageKind =
    rawKind === "handoff" || rawKind === "reply" ? rawKind : "question";
  return {
    messageId,
    threadId: asString(r.thread_id),
    parentMessageId: asNullableString(r.parent_message_id),
    fromBotId: asString(r.from_bot_id),
    toBotId: asString(r.to_bot_id),
    messageKind,
    callerTier: asString(r.caller_tier) || "manager",
    body: typeof r.body === "string" ? r.body : "",
    hopNo: Math.max(1, asInt(r.hop_no, 1)),
    targetHostId: asNullableString(r.target_host_id),
    wakesTarget: r.wakes_target === true,
    wakeSuppressedReason: asNullableString(r.wake_suppressed_reason),
    readAt: asNullableString(r.read_at),
    createdAt: asNullableString(r.created_at),
  };
}

function parseBotGroupRoom(raw: unknown): BotGroupRoom | null {
  const r = asRecord(raw);
  const roomId = asString(r.room_id);
  if (!roomId) return null;
  const status: BotGroupRoomStatus =
    asString(r.status) === "archived" ? "archived" : "active";
  return {
    roomId,
    name: asString(r.name) || roomId,
    topic: asString(r.topic),
    status,
    workItemId: asNullableString(r.work_item_id),
    targetHostId: asNullableString(r.target_host_id),
    maxWakesPerMessage: Math.max(1, asInt(r.max_wakes_per_message, 2)),
    maxAutoRounds: Math.max(2, asInt(r.max_auto_rounds, 6)),
    autoRoundCount: Math.max(0, asInt(r.auto_round_count, 0)),
    createdBy: asString(r.created_by) || "operator",
    createdAt: asNullableString(r.created_at),
    updatedAt: asNullableString(r.updated_at),
    archivedAt: asNullableString(r.archived_at),
  };
}

function parseBotGroupRoomMember(raw: unknown, fallbackRoomId = ""): BotGroupRoomMember | null {
  const r = asRecord(raw);
  const botId = asString(r.bot_id);
  if (!botId) return null;
  const rawRole = asString(r.role);
  const role: BotGroupRoomRole =
    rawRole === "coordinator" || rawRole === "observer" ? rawRole : "member";
  return {
    roomId: asString(r.room_id) || fallbackRoomId,
    botId,
    name: asString(r.name) || botId,
    role,
    muted: r.muted === true,
    enabled: r.enabled !== false,
    joinedAt: asNullableString(r.joined_at),
  };
}

function parseBotGroupRoomMessage(raw: unknown, fallbackRoomId = ""): BotGroupRoomMessage | null {
  const r = asRecord(raw);
  const messageId = asString(r.message_id);
  if (!messageId) return null;
  const rawKind = asString(r.sender_kind);
  const senderKind: "operator" | "bot" | "system" =
    rawKind === "operator" || rawKind === "system" ? rawKind : "bot";
  return {
    messageId,
    roomId: asString(r.room_id) || fallbackRoomId,
    senderKind,
    senderId: asString(r.sender_id),
    body: typeof r.body === "string" ? r.body : "",
    mentions: asStringArray(r.mentions ?? r.mentions_json),
    wokenBots: asStringArray(r.woken_bots ?? r.woken_bots_json),
    suppressedBots: asStringArray(r.suppressed_bots ?? r.suppressed_bots_json),
    wakeSuppressedReason: asNullableString(r.wake_suppressed_reason),
    replyToMessageId: asNullableString(r.reply_to_message_id),
    roundNo: Math.max(1, asInt(r.round_no, 1)),
    createdAt: asNullableString(r.created_at),
  };
}

async function postBotCollabEndpoint(
  auth: ServerAuthParams,
  apiPath: string,
  payload: Record<string, unknown>,
  defaultTimeoutMs = 4_000,
): Promise<{
  ok: boolean;
  statusCode: number;
  result: Record<string, unknown> | null;
  errorCode: string;
  reason: string;
  errorMessage: string;
  isUnsupported: boolean;
  isDisabled: boolean;
}> {
  const origin = new URL(auth.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}${apiPath}`,
    method: "POST",
    headers: buildHeaders(auth),
    body: JSON.stringify(payload),
    timeoutMs: auth.timeoutMs ?? defaultTimeoutMs,
    pinnedSha256: auth.pinnedSha256,
  });
  const envelope = parseEnvelope(res.body);
  if (res.statusCode >= 200 && res.statusCode < 300 && envelope?.status === "ok") {
    return {
      ok: true,
      statusCode: res.statusCode,
      result: asRecord(envelope.result),
      errorCode: "",
      reason: "",
      errorMessage: "",
      isUnsupported: false,
      isDisabled: false,
    };
  }
  const info = extractErrorInfo(res.statusCode, envelope, res.body);
  return {
    ok: false,
    statusCode: res.statusCode,
    result: null,
    errorCode: info.code,
    reason: info.reason,
    errorMessage: info.message,
    isUnsupported: info.isUnsupported,
    isDisabled: info.isDisabled,
  };
}

export async function fetchBotMailSettings(auth: ServerAuthParams): Promise<BotMailSettings> {
  try {
    const res = await postBotCollabEndpoint(auth, "/api/v1/bot_mail/settings/get", {});
    if (!res.ok) {
      return {
        supported: !res.isUnsupported,
        enabled: false,
        maxHops: 3,
      };
    }
    return {
      supported: true,
      enabled: res.result?.enabled === true,
      maxHops: Math.max(1, asInt(res.result?.max_hops, 3)),
    };
  } catch {
    return { supported: false, enabled: false, maxHops: 3 };
  }
}

export async function fetchBotRoomSettings(auth: ServerAuthParams): Promise<BotRoomSettings> {
  try {
    const res = await postBotCollabEndpoint(auth, "/api/v1/bot_rooms/settings/get", {});
    if (!res.ok) {
      return {
        supported: !res.isUnsupported,
        enabled: false,
        defaultMaxWakesPerMessage: 2,
        defaultMaxAutoRounds: 6,
      };
    }
    return {
      supported: true,
      enabled: res.result?.enabled === true,
      defaultMaxWakesPerMessage: Math.max(1, asInt(res.result?.default_max_wakes_per_message, 2)),
      defaultMaxAutoRounds: Math.max(2, asInt(res.result?.default_max_auto_rounds, 6)),
    };
  } catch {
    return {
      supported: false,
      enabled: false,
      defaultMaxWakesPerMessage: 2,
      defaultMaxAutoRounds: 6,
    };
  }
}

export async function listBotMailDirectory(
  auth: ServerAuthParams,
  input?: { query?: string },
): Promise<BotDirectoryListResult> {
  try {
    const body: Record<string, unknown> = {};
    if (input?.query && input.query.trim()) {
      body.query = input.query.trim();
    }
    const res = await postBotCollabEndpoint(auth, "/api/v1/bot_mail/directory", body);
    if (!res.ok) {
      return {
        ok: res.isUnsupported || res.isDisabled,
        supported: !res.isUnsupported,
        enabled: !res.isUnsupported && !res.isDisabled,
        bots: [],
        total: 0,
        ...(res.isUnsupported || res.isDisabled ? {} : { error: res.errorMessage }),
      };
    }
    const rawBots = Array.isArray(res.result?.bots) ? res.result.bots : [];
    const bots = rawBots
      .map(parseBotDirectoryEntry)
      .filter((item): item is BotDirectoryEntry => item !== null);
    return {
      ok: true,
      supported: true,
      enabled: true,
      bots,
      total: Math.max(bots.length, asInt(res.result?.total, bots.length)),
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      bots: [],
      total: 0,
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export async function listBotMailThreads(
  auth: ServerAuthParams,
  input?: {
    botId?: string;
    status?: BotMailThreadStatus;
    workItemId?: string;
    limit?: number;
    cursor?: string | null;
  },
): Promise<BotMailThreadsListResult> {
  try {
    const body: Record<string, unknown> = {};
    if (input?.botId) body.bot_id = input.botId;
    if (input?.status) body.status = input.status;
    if (input?.workItemId) body.work_item_id = input.workItemId;
    if (typeof input?.limit === "number" && input.limit > 0) body.limit = Math.floor(input.limit);
    if (input?.cursor) body.cursor = input.cursor;

    const res = await postBotCollabEndpoint(auth, "/api/v1/bot_mail/threads/list", body);
    if (!res.ok) {
      return {
        ok: res.isUnsupported || res.isDisabled,
        supported: !res.isUnsupported,
        enabled: !res.isUnsupported && !res.isDisabled,
        threads: [],
        nextCursor: null,
        ...(res.isUnsupported || res.isDisabled ? {} : { error: res.errorMessage }),
      };
    }
    const rawThreads = Array.isArray(res.result?.threads) ? res.result.threads : [];
    const threads = rawThreads
      .map(parseBotMailThread)
      .filter((item): item is BotMailThread => item !== null);
    return {
      ok: true,
      supported: true,
      enabled: true,
      threads,
      nextCursor: asNullableString(res.result?.next_cursor),
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      threads: [],
      nextCursor: null,
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export async function getBotMailThread(
  auth: ServerAuthParams,
  input: { threadId: string },
): Promise<BotMailThreadGetResult> {
  try {
    const threadId = asString(input.threadId);
    if (!threadId) {
      return {
        ok: false,
        supported: true,
        enabled: true,
        thread: null,
        messages: [],
        error: "threadId is required",
      };
    }
    const res = await postBotCollabEndpoint(auth, "/api/v1/bot_mail/threads/get", {
      thread_id: threadId,
    });
    if (!res.ok) {
      return {
        ok: false,
        supported: !res.isUnsupported,
        enabled: !res.isUnsupported && !res.isDisabled,
        thread: null,
        messages: [],
        error: res.errorMessage,
      };
    }
    const thread = parseBotMailThread(res.result?.thread);
    const rawMsgs = Array.isArray(res.result?.messages) ? res.result.messages : [];
    const messages = rawMsgs
      .map(parseBotMailMessage)
      .filter((item): item is BotMailMessage => item !== null);
    return {
      ok: true,
      supported: true,
      enabled: true,
      thread,
      messages,
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      thread: null,
      messages: [],
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export async function sendBotMail(
  auth: ServerAuthParams,
  input: BotMailSendInput,
): Promise<BotMailSendResult> {
  try {
    const payload: Record<string, unknown> = {
      from_bot_id: asString(input.fromBotId),
      to_bot_id: asString(input.toBotId),
      kind: input.kind,
      subject: asString(input.subject),
      body: input.body,
    };
    if (input.workItemId) payload.work_item_id = input.workItemId;
    if (input.targetHostId) payload.target_host_id = input.targetHostId;
    if (input.idempotencyKey) payload.idempotency_key = input.idempotencyKey;

    const res = await postBotCollabEndpoint(auth, "/api/v1/bot_mail/send", payload, 8_000);
    if (!res.ok) {
      return {
        ok: false,
        supported: !res.isUnsupported,
        enabled: !res.isUnsupported && !res.isDisabled,
        thread: null,
        message: null,
        deduplicated: false,
        error: res.errorMessage,
        ...(res.errorCode ? { errorCode: res.errorCode } : {}),
        ...(res.reason ? { reason: res.reason } : {}),
      };
    }
    return {
      ok: true,
      supported: true,
      enabled: true,
      thread: parseBotMailThread(res.result?.thread),
      message: parseBotMailMessage(res.result?.message),
      deduplicated: res.result?.deduplicated === true,
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      thread: null,
      message: null,
      deduplicated: false,
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export async function replyBotMail(
  auth: ServerAuthParams,
  input: BotMailReplyInput,
): Promise<BotMailReplyResult> {
  try {
    const payload: Record<string, unknown> = {
      message_id: asString(input.messageId),
      from_bot_id: asString(input.fromBotId),
      body: input.body,
    };
    if (input.idempotencyKey) payload.idempotency_key = input.idempotencyKey;

    const res = await postBotCollabEndpoint(auth, "/api/v1/bot_mail/reply", payload, 8_000);
    if (!res.ok) {
      return {
        ok: false,
        supported: !res.isUnsupported,
        enabled: !res.isUnsupported && !res.isDisabled,
        thread: null,
        message: null,
        deduplicated: false,
        error: res.errorMessage,
        ...(res.errorCode ? { errorCode: res.errorCode } : {}),
        ...(res.reason ? { reason: res.reason } : {}),
      };
    }
    return {
      ok: true,
      supported: true,
      enabled: true,
      thread: parseBotMailThread(res.result?.thread),
      message: parseBotMailMessage(res.result?.message),
      deduplicated: res.result?.deduplicated === true,
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      thread: null,
      message: null,
      deduplicated: false,
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export async function closeBotMailThread(
  auth: ServerAuthParams,
  input: { threadId: string; reason?: string },
): Promise<BotMailCloseResult> {
  try {
    const payload: Record<string, unknown> = {
      thread_id: asString(input.threadId),
    };
    if (input.reason && input.reason.trim()) payload.reason = input.reason.trim();

    const res = await postBotCollabEndpoint(auth, "/api/v1/bot_mail/threads/close", payload, 6_000);
    if (!res.ok) {
      return {
        ok: false,
        supported: !res.isUnsupported,
        enabled: !res.isUnsupported && !res.isDisabled,
        thread: null,
        error: res.errorMessage,
      };
    }
    return {
      ok: true,
      supported: true,
      enabled: true,
      thread: parseBotMailThread(res.result?.thread),
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      thread: null,
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export async function listBotGroupRooms(
  auth: ServerAuthParams,
  input?: {
    status?: BotGroupRoomStatus;
    botId?: string;
    workItemId?: string;
    limit?: number;
  },
): Promise<BotRoomsListResult> {
  try {
    const body: Record<string, unknown> = {};
    if (input?.status) body.status = input.status;
    if (input?.botId) body.bot_id = input.botId;
    if (input?.workItemId) body.work_item_id = input.workItemId;
    if (typeof input?.limit === "number" && input.limit > 0) body.limit = Math.floor(input.limit);

    const res = await postBotCollabEndpoint(auth, "/api/v1/bot_rooms/list", body);
    if (!res.ok) {
      return {
        ok: res.isUnsupported || res.isDisabled,
        supported: !res.isUnsupported,
        enabled: !res.isUnsupported && !res.isDisabled,
        rooms: [],
        ...(res.isUnsupported || res.isDisabled ? {} : { error: res.errorMessage }),
      };
    }
    const rawRooms = Array.isArray(res.result?.rooms) ? res.result.rooms : [];
    const rooms = rawRooms
      .map(parseBotGroupRoom)
      .filter((item): item is BotGroupRoom => item !== null);
    return {
      ok: true,
      supported: true,
      enabled: true,
      rooms,
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      rooms: [],
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export async function getBotGroupRoom(
  auth: ServerAuthParams,
  input: { roomId: string; limit?: number },
): Promise<BotRoomGetResult> {
  try {
    const roomId = asString(input.roomId);
    if (!roomId) {
      return {
        ok: false,
        supported: true,
        enabled: true,
        room: null,
        members: [],
        messages: [],
        error: "roomId is required",
      };
    }
    const body: Record<string, unknown> = { room_id: roomId };
    if (typeof input.limit === "number" && input.limit > 0) {
      body.limit = Math.floor(input.limit);
    }
    const res = await postBotCollabEndpoint(auth, "/api/v1/bot_rooms/get", body);
    if (!res.ok) {
      return {
        ok: false,
        supported: !res.isUnsupported,
        enabled: !res.isUnsupported && !res.isDisabled,
        room: null,
        members: [],
        messages: [],
        error: res.errorMessage,
      };
    }
    const room = parseBotGroupRoom(res.result?.room);
    const rawMembers = Array.isArray(res.result?.members) ? res.result.members : [];
    const members = rawMembers
      .map((m) => parseBotGroupRoomMember(m, roomId))
      .filter((item): item is BotGroupRoomMember => item !== null);
    const rawMessages = Array.isArray(res.result?.messages) ? res.result.messages : [];
    const messages = rawMessages
      .map((m) => parseBotGroupRoomMessage(m, roomId))
      .filter((item): item is BotGroupRoomMessage => item !== null);
    return {
      ok: true,
      supported: true,
      enabled: true,
      room,
      members,
      messages,
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      room: null,
      members: [],
      messages: [],
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export async function postBotGroupRoomMessage(
  auth: ServerAuthParams,
  input: BotRoomPostInput,
): Promise<BotRoomPostResult> {
  try {
    const payload: Record<string, unknown> = {
      room_id: asString(input.roomId),
      body: input.body,
    };
    if (input.replyToMessageId) payload.reply_to_message_id = input.replyToMessageId;
    if (input.idempotencyKey) payload.idempotency_key = input.idempotencyKey;

    const res = await postBotCollabEndpoint(auth, "/api/v1/bot_rooms/post", payload, 8_000);
    if (!res.ok) {
      return {
        ok: false,
        supported: !res.isUnsupported,
        enabled: !res.isUnsupported && !res.isDisabled,
        message: null,
        wokenBots: [],
        suppressedBots: [],
        error: res.errorMessage,
        ...(res.errorCode ? { errorCode: res.errorCode } : {}),
        ...(res.reason ? { reason: res.reason } : {}),
      };
    }
    return {
      ok: true,
      supported: true,
      enabled: true,
      message: parseBotGroupRoomMessage(res.result?.message, input.roomId),
      wokenBots: asStringArray(res.result?.woken_bots),
      suppressedBots: asStringArray(res.result?.suppressed_bots),
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      message: null,
      wokenBots: [],
      suppressedBots: [],
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export function summarizeBotMailThreads(threads: readonly BotMailThread[]): {
  openMailCount: number;
  pendingHandoffCount: number;
  circuitBrokenCount: number;
  activeThreads: BotMailThread[];
} {
  let openMailCount = 0;
  let pendingHandoffCount = 0;
  let circuitBrokenCount = 0;
  const activeThreads: BotMailThread[] = [];

  for (const t of threads) {
    if (t.status === "circuit_broken") {
      circuitBrokenCount += 1;
      openMailCount += 1;
      activeThreads.push(t);
    } else if (t.status === "open") {
      openMailCount += 1;
      if (t.kind === "handoff") {
        pendingHandoffCount += 1;
      }
      activeThreads.push(t);
    }
  }

  activeThreads.sort((a, b) => {
    const pa = a.status === "circuit_broken" ? 0 : a.kind === "handoff" ? 1 : 2;
    const pb = b.status === "circuit_broken" ? 0 : b.kind === "handoff" ? 1 : 2;
    if (pa !== pb) return pa - pb;
    return (b.updatedAt || "").localeCompare(a.updatedAt || "");
  });

  return {
    openMailCount,
    pendingHandoffCount,
    circuitBrokenCount,
    activeThreads,
  };
}

export async function fetchBotCollabSummary(
  auth: ServerAuthParams,
  options?: { limit?: number },
): Promise<BotCollabSummaryResult> {
  try {
    const limit = Math.max(1, Math.min(50, Math.floor(options?.limit ?? 12)));
    const [mailSettings, roomSettings] = await Promise.all([
      fetchBotMailSettings(auth),
      fetchBotRoomSettings(auth),
    ]);

    const [threadsRes, roomsRes] = await Promise.all([
      mailSettings.enabled
        ? listBotMailThreads(auth, { limit })
        : Promise.resolve<BotMailThreadsListResult>({
            ok: true,
            supported: mailSettings.supported,
            enabled: false,
            threads: [],
            nextCursor: null,
          }),
      roomSettings.enabled
        ? listBotGroupRooms(auth, { status: "active", limit })
        : Promise.resolve<BotRoomsListResult>({
            ok: true,
            supported: roomSettings.supported,
            enabled: false,
            rooms: [],
          }),
    ]);

    const mailEnabled = mailSettings.enabled && threadsRes.enabled;
    const roomsEnabled = roomSettings.enabled && roomsRes.enabled;
    const stats = summarizeBotMailThreads(mailEnabled ? threadsRes.threads : []);

    return {
      ok: true,
      mailSupported: mailSettings.supported && threadsRes.supported,
      mailEnabled,
      roomsSupported: roomSettings.supported && roomsRes.supported,
      roomsEnabled,
      openMailCount: stats.openMailCount,
      pendingHandoffCount: stats.pendingHandoffCount,
      circuitBrokenCount: stats.circuitBrokenCount,
      threads: stats.activeThreads,
      rooms: roomsEnabled ? roomsRes.rooms : [],
    };
  } catch (err) {
    return {
      ok: false,
      mailSupported: false,
      mailEnabled: false,
      roomsSupported: false,
      roomsEnabled: false,
      openMailCount: 0,
      pendingHandoffCount: 0,
      circuitBrokenCount: 0,
      threads: [],
      rooms: [],
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export interface RegisterBotCollabIpcDeps {
  ipcMain: Pick<IpcMain, "handle">;
  isTrustedShellSender: (sender: WebContents) => boolean;
  getActiveServerAuthParams: () => Promise<ServerAuthParams>;
  onSummaryUpdated?: (summary: BotCollabSummaryResult) => void;
}

export function registerBotCollabIpc(deps: RegisterBotCollabIpcDeps): void {
  const { ipcMain, isTrustedShellSender, getActiveServerAuthParams, onSummaryUpdated } = deps;

  const assertTrusted = (sender: WebContents, channel: string): void => {
    if (!isTrustedShellSender(sender)) {
      throw new Error(`Unauthorized sender for ${channel}`);
    }
  };

  ipcMain.handle(
    "botCollab:summary",
    async (event, input?: { limit?: number }): Promise<BotCollabSummaryResult> => {
      assertTrusted(event.sender, "botCollab:summary");
      try {
        const auth = await getActiveServerAuthParams();
        const summary = await fetchBotCollabSummary(auth, input);
        if (summary.ok) {
          onSummaryUpdated?.(summary);
        }
        return summary;
      } catch (err) {
        return {
          ok: false,
          mailSupported: false,
          mailEnabled: false,
          roomsSupported: false,
          roomsEnabled: false,
          openMailCount: 0,
          pendingHandoffCount: 0,
          circuitBrokenCount: 0,
          threads: [],
          rooms: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "botCollab:directory",
    async (event, input?: { query?: string }): Promise<BotDirectoryListResult> => {
      assertTrusted(event.sender, "botCollab:directory");
      try {
        const auth = await getActiveServerAuthParams();
        return await listBotMailDirectory(auth, input);
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          bots: [],
          total: 0,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "botCollab:listThreads",
    async (
      event,
      input?: {
        botId?: string;
        status?: BotMailThreadStatus;
        workItemId?: string;
        limit?: number;
        cursor?: string | null;
      },
    ): Promise<BotMailThreadsListResult> => {
      assertTrusted(event.sender, "botCollab:listThreads");
      try {
        const auth = await getActiveServerAuthParams();
        return await listBotMailThreads(auth, input);
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          threads: [],
          nextCursor: null,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "botCollab:getThread",
    async (event, input: { threadId: string }): Promise<BotMailThreadGetResult> => {
      assertTrusted(event.sender, "botCollab:getThread");
      try {
        const auth = await getActiveServerAuthParams();
        return await getBotMailThread(auth, input ?? { threadId: "" });
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          thread: null,
          messages: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "botCollab:sendMail",
    async (event, input: BotMailSendInput): Promise<BotMailSendResult> => {
      assertTrusted(event.sender, "botCollab:sendMail");
      try {
        const auth = await getActiveServerAuthParams();
        return await sendBotMail(auth, input);
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          thread: null,
          message: null,
          deduplicated: false,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "botCollab:replyMail",
    async (event, input: BotMailReplyInput): Promise<BotMailReplyResult> => {
      assertTrusted(event.sender, "botCollab:replyMail");
      try {
        const auth = await getActiveServerAuthParams();
        return await replyBotMail(auth, input);
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          thread: null,
          message: null,
          deduplicated: false,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "botCollab:closeThread",
    async (event, input: { threadId: string; reason?: string }): Promise<BotMailCloseResult> => {
      assertTrusted(event.sender, "botCollab:closeThread");
      try {
        const auth = await getActiveServerAuthParams();
        return await closeBotMailThread(auth, input ?? { threadId: "" });
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          thread: null,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "botCollab:listRooms",
    async (
      event,
      input?: {
        status?: BotGroupRoomStatus;
        botId?: string;
        workItemId?: string;
        limit?: number;
      },
    ): Promise<BotRoomsListResult> => {
      assertTrusted(event.sender, "botCollab:listRooms");
      try {
        const auth = await getActiveServerAuthParams();
        return await listBotGroupRooms(auth, input);
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          rooms: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "botCollab:getRoom",
    async (event, input: { roomId: string; limit?: number }): Promise<BotRoomGetResult> => {
      assertTrusted(event.sender, "botCollab:getRoom");
      try {
        const auth = await getActiveServerAuthParams();
        return await getBotGroupRoom(auth, input ?? { roomId: "" });
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          room: null,
          members: [],
          messages: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "botCollab:postRoom",
    async (event, input: BotRoomPostInput): Promise<BotRoomPostResult> => {
      assertTrusted(event.sender, "botCollab:postRoom");
      try {
        const auth = await getActiveServerAuthParams();
        return await postBotGroupRoomMessage(auth, input);
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          message: null,
          wokenBots: [],
          suppressedBots: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
}
