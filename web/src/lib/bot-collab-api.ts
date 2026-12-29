import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";
import { realtimeHub, type RealtimeHub } from "@/lib/realtime-hub";

// --- Shared error helpers ---

/**
 * True when a Bot Collaboration endpoint is disabled (`bot_collab.*.enabled=false`)
 * or absent on an older Looper server (404 / 403 feature_disabled).
 * Distinguishes `device_read_only` and `worker_handoff_forbidden` so callers can
 * still surface actionable permission errors on write operations.
 */
export function isBotCollabUnavailableError(error: unknown): boolean {
  if (!(error instanceof V1Error)) return false;
  const reason = typeof error.details?.reason === "string" ? error.details.reason : "";
  if (reason === "feature_disabled") return true;
  if (reason === "device_read_only" || reason === "worker_handoff_forbidden") return false;
  const code = error.code.toLowerCase();
  if (error.status === 404 || code === "not_found") return true;
  if (error.status === 403 || code === "forbidden") return true;
  return false;
}

export function isReadOnlyDeviceError(error: unknown): boolean {
  return error instanceof V1Error && error.status === 403 && error.details?.reason === "device_read_only";
}

function unwrapImmediate<T>(result: T | V1PendingConfirmation): T {
  if (result && typeof result === "object" && "status" in result && result.status === "needs_confirmation") {
    throw new V1Error(202, "unavailable", "The server asked to confirm this request.");
  }
  return result as T;
}

// --- Shared Peer Bot Directory ---

export interface PeerBotDirectoryEntry {
  id: string;
  name: string;
  description?: string;
  routing_hint?: string;
  scope?: string;
  aliases?: string[];
  enabled?: boolean;
}

export interface PeerBotDirectoryResult {
  bots: PeerBotDirectoryEntry[];
  total: number;
}

export async function listPeerBotDirectory(
  params: { query?: string } = {},
  signal?: AbortSignal,
): Promise<PeerBotDirectoryResult> {
  return unwrapImmediate(await callV1<PeerBotDirectoryResult>("/api/v1/bot_mail/directory", params, { signal }));
}

// --- Track A: Async Bot Mail ---

export type BotMailKind = "question" | "handoff";
export type BotMailMessageKind = "question" | "handoff" | "reply";
export type BotMailThreadStatus = "open" | "answered" | "accepted" | "closed" | "circuit_broken";
export type BotMailWakeSuppressedReason =
  | "polite_ack_echo"
  | "hop_limit_reached"
  | "thread_closed"
  | "handoff_terminal";

export interface BotMailSettings {
  enabled: boolean;
  max_hops: number;
}

export interface BotMailThread {
  thread_id: string;
  subject: string;
  kind: BotMailKind;
  status: BotMailThreadStatus | string;
  initiator_bot_id: string;
  current_owner_bot_id: string;
  work_item_id: string | null;
  target_host_id?: string | null;
  hop_count: number;
  max_hops: number;
  effective_capabilities_json?: string[];
  circuit_break_reason?: string | null;
  created_at: string | null;
  updated_at: string | null;
  closed_at?: string | null;
}

export interface BotMailMessage {
  message_id: string;
  thread_id: string;
  parent_message_id: string | null;
  from_bot_id: string;
  to_bot_id: string;
  message_kind: BotMailMessageKind | string;
  caller_tier?: string;
  body: string;
  hop_no: number;
  target_host_id?: string | null;
  idempotency_key?: string | null;
  wakes_target: boolean;
  wake_suppressed_reason: BotMailWakeSuppressedReason | string | null;
  read_at?: string | null;
  created_at: string | null;
}

export interface BotMailThreadListResult {
  threads: BotMailThread[];
  next_cursor: string | null;
}

export interface BotMailThreadGetResult {
  thread: BotMailThread;
  messages: BotMailMessage[];
}

export interface BotMailSendResult {
  thread: BotMailThread;
  message: BotMailMessage;
  deduplicated: boolean;
}

export async function getBotMailSettings(signal?: AbortSignal): Promise<BotMailSettings> {
  return unwrapImmediate(await callV1<BotMailSettings>("/api/v1/bot_mail/settings/get", {}, { signal }));
}

export async function setBotMailSettings(
  params: { enabled?: boolean; max_hops?: number },
  signal?: AbortSignal,
): Promise<BotMailSettings> {
  return unwrapImmediate(await callV1<BotMailSettings>("/api/v1/bot_mail/settings/set", params, { signal }));
}

export async function listBotMailThreads(
  params: {
    bot_id?: string;
    status?: BotMailThreadStatus | string;
    work_item_id?: string;
    limit?: number;
    cursor?: string | null;
  } = {},
  signal?: AbortSignal,
): Promise<BotMailThreadListResult> {
  return unwrapImmediate(await callV1<BotMailThreadListResult>("/api/v1/bot_mail/threads/list", params, { signal }));
}

export async function getBotMailThread(
  thread_id: string,
  signal?: AbortSignal,
): Promise<BotMailThreadGetResult> {
  return unwrapImmediate(await callV1<BotMailThreadGetResult>("/api/v1/bot_mail/threads/get", { thread_id }, { signal }));
}

export async function sendBotMail(
  params: {
    from_bot_id: string;
    to_bot_id: string;
    kind: BotMailKind;
    subject: string;
    body: string;
    work_item_id?: string | null;
    target_host_id?: string | null;
    idempotency_key?: string | null;
  },
  signal?: AbortSignal,
): Promise<BotMailSendResult> {
  return unwrapImmediate(await callV1<BotMailSendResult>("/api/v1/bot_mail/send", params, { signal }));
}

export async function replyBotMail(
  params: {
    message_id: string;
    from_bot_id: string;
    body: string;
    idempotency_key?: string | null;
  },
  signal?: AbortSignal,
): Promise<BotMailSendResult> {
  return unwrapImmediate(await callV1<BotMailSendResult>("/api/v1/bot_mail/reply", params, { signal }));
}

export async function closeBotMailThread(
  thread_id: string,
  options: { reason?: string; signal?: AbortSignal } = {},
): Promise<{ thread: BotMailThread }> {
  const { signal, ...rest } = options;
  return unwrapImmediate(
    await callV1<{ thread: BotMailThread }>("/api/v1/bot_mail/threads/close", { thread_id, ...rest }, { signal }),
  );
}

// --- Track B: Multi-Bot Group Rooms ---

export type BotRoomStatus = "active" | "archived";
export type BotRoomMemberRole = "coordinator" | "member" | "observer";
export type BotRoomSenderKind = "operator" | "bot" | "system";
export type BotRoomWakeSuppressedReason =
  | "polite_ack_echo"
  | "no_explicit_mention"
  | "fanout_capped"
  | "auto_round_limit"
  | "observer_or_muted";

export interface BotRoomSettings {
  enabled: boolean;
  default_max_wakes_per_message: number;
  default_max_auto_rounds: number;
}

export interface BotGroupRoom {
  room_id: string;
  name: string;
  topic: string;
  status: BotRoomStatus | string;
  work_item_id: string | null;
  target_host_id?: string | null;
  max_wakes_per_message: number;
  max_auto_rounds: number;
  auto_round_count: number;
  created_by?: string;
  created_at: string | null;
  updated_at: string | null;
  archived_at?: string | null;
}

export interface BotGroupRoomMember {
  room_id?: string;
  bot_id: string;
  name?: string;
  role: BotRoomMemberRole | string;
  muted: boolean;
  enabled?: boolean;
  online?: boolean;
  joined_at?: string | null;
}

export interface BotGroupRoomMessage {
  message_id: string;
  room_id: string;
  sender_kind: BotRoomSenderKind | string;
  sender_id: string;
  body: string;
  mentions?: string[];
  mentions_json?: string[];
  woken_bots?: string[];
  woken_bots_json?: string[];
  suppressed_bots?: string[];
  suppressed_bots_json?: string[];
  wake_suppressed_reason: BotRoomWakeSuppressedReason | string | null;
  reply_to_message_id?: string | null;
  round_no: number;
  created_at: string | null;
}

export interface BotRoomGetResult {
  room: BotGroupRoom;
  members: BotGroupRoomMember[];
  messages: BotGroupRoomMessage[];
}

export interface BotRoomPostResult {
  message: BotGroupRoomMessage;
  woken_bots: string[];
  suppressed_bots: string[];
}

export async function getBotRoomSettings(signal?: AbortSignal): Promise<BotRoomSettings> {
  return unwrapImmediate(await callV1<BotRoomSettings>("/api/v1/bot_rooms/settings/get", {}, { signal }));
}

export async function setBotRoomSettings(
  params: {
    enabled?: boolean;
    default_max_wakes_per_message?: number;
    default_max_auto_rounds?: number;
  },
  signal?: AbortSignal,
): Promise<BotRoomSettings> {
  return unwrapImmediate(await callV1<BotRoomSettings>("/api/v1/bot_rooms/settings/set", params, { signal }));
}

export async function listBotRooms(
  params: { status?: BotRoomStatus; bot_id?: string; work_item_id?: string; limit?: number } = {},
  signal?: AbortSignal,
): Promise<{ rooms: BotGroupRoom[] }> {
  return unwrapImmediate(await callV1<{ rooms: BotGroupRoom[] }>("/api/v1/bot_rooms/list", params, { signal }));
}

export async function createBotRoom(
  params: {
    name: string;
    topic?: string;
    member_bot_ids: string[];
    coordinator_bot_id?: string | null;
    work_item_id?: string | null;
    target_host_id?: string | null;
    max_wakes_per_message?: number;
    max_auto_rounds?: number;
  },
  signal?: AbortSignal,
): Promise<{ room: BotGroupRoom; members: BotGroupRoomMember[] }> {
  return unwrapImmediate(
    await callV1<{ room: BotGroupRoom; members: BotGroupRoomMember[] }>("/api/v1/bot_rooms/create", params, { signal }),
  );
}

export async function getBotRoom(
  room_id: string,
  options: { limit?: number; signal?: AbortSignal } = {},
): Promise<BotRoomGetResult> {
  const { signal, ...rest } = options;
  return unwrapImmediate(await callV1<BotRoomGetResult>("/api/v1/bot_rooms/get", { room_id, ...rest }, { signal }));
}

export async function updateBotRoomMembers(
  params: {
    room_id: string;
    add_bot_ids?: string[];
    remove_bot_ids?: string[];
    roles?: Record<string, BotRoomMemberRole>;
    muted?: Record<string, boolean>;
  },
  signal?: AbortSignal,
): Promise<{ room_id: string; members: BotGroupRoomMember[] }> {
  return unwrapImmediate(
    await callV1<{ room_id: string; members: BotGroupRoomMember[] }>("/api/v1/bot_rooms/members/update", params, {
      signal,
    }),
  );
}

export async function postBotRoomMessage(
  params: {
    room_id: string;
    body: string;
    reply_to_message_id?: string | null;
    idempotency_key?: string | null;
  },
  signal?: AbortSignal,
): Promise<BotRoomPostResult> {
  return unwrapImmediate(await callV1<BotRoomPostResult>("/api/v1/bot_rooms/post", params, { signal }));
}

export async function archiveBotRoom(
  room_id: string,
  signal?: AbortSignal,
): Promise<{ room: BotGroupRoom }> {
  return unwrapImmediate(await callV1<{ room: BotGroupRoom }>("/api/v1/bot_rooms/archive", { room_id }, { signal }));
}

// --- Normalized field helpers ---

export function messageMentions(msg: BotGroupRoomMessage): string[] {
  return msg.mentions ?? msg.mentions_json ?? [];
}

export function messageWokenBots(msg: BotGroupRoomMessage): string[] {
  return msg.woken_bots ?? msg.woken_bots_json ?? [];
}

export function messageSuppressedBots(msg: BotGroupRoomMessage): string[] {
  return msg.suppressed_bots ?? msg.suppressed_bots_json ?? [];
}

// --- SSE Event Topics & Adapters ---

export const BOT_MAIL_UPDATED_TOPIC = "bot_mail.updated" as const;
export const BOT_ROOM_MESSAGE_TOPIC = "bot_room.message" as const;

export interface BotMailUpdatedEvent {
  type: "bot_mail.updated";
  thread_id: string;
  message_id?: string;
  kind?: BotMailKind | string;
  status?: BotMailThreadStatus | string;
  from_bot_id?: string;
  to_bot_id?: string;
  work_item_id?: string | null;
  wakes_target?: boolean;
  wake_suppressed_reason?: BotMailWakeSuppressedReason | string | null;
  updated_at?: string;
}

export interface BotRoomMessageEvent {
  type: "bot_room.message";
  room_id: string;
  message_id?: string;
  sender_kind?: BotRoomSenderKind | string;
  sender_id?: string;
  mentions?: string[];
  woken_bots?: string[];
  suppressed_bots?: string[];
  wake_suppressed_reason?: BotRoomWakeSuppressedReason | string | null;
  auto_round_count?: number;
  created_at?: string;
}

export function subscribeBotMailUpdates(
  handler: (event: BotMailUpdatedEvent) => void,
  hub: RealtimeHub = realtimeHub,
): () => void {
  return hub.subscribe([BOT_MAIL_UPDATED_TOPIC], (_topic, data) => {
    if (typeof data.thread_id !== "string" || !data.thread_id) return;
    handler({
      type: "bot_mail.updated",
      thread_id: data.thread_id,
      message_id: typeof data.message_id === "string" ? data.message_id : undefined,
      kind: typeof data.kind === "string" ? data.kind : undefined,
      status: typeof data.status === "string" ? data.status : undefined,
      from_bot_id: typeof data.from_bot_id === "string" ? data.from_bot_id : undefined,
      to_bot_id: typeof data.to_bot_id === "string" ? data.to_bot_id : undefined,
      work_item_id: typeof data.work_item_id === "string" ? data.work_item_id : null,
      wakes_target: typeof data.wakes_target === "boolean" ? data.wakes_target : undefined,
      wake_suppressed_reason:
        typeof data.wake_suppressed_reason === "string" ? data.wake_suppressed_reason : null,
      updated_at: typeof data.updated_at === "string" ? data.updated_at : undefined,
    });
  });
}

export function subscribeBotRoomMessages(
  handler: (event: BotRoomMessageEvent) => void,
  hub: RealtimeHub = realtimeHub,
): () => void {
  return hub.subscribe([BOT_ROOM_MESSAGE_TOPIC], (_topic, data) => {
    if (typeof data.room_id !== "string" || !data.room_id) return;
    handler({
      type: "bot_room.message",
      room_id: data.room_id,
      message_id: typeof data.message_id === "string" ? data.message_id : undefined,
      sender_kind: typeof data.sender_kind === "string" ? data.sender_kind : undefined,
      sender_id: typeof data.sender_id === "string" ? data.sender_id : undefined,
      mentions: Array.isArray(data.mentions) ? data.mentions.filter((v): v is string => typeof v === "string") : undefined,
      woken_bots: Array.isArray(data.woken_bots)
        ? data.woken_bots.filter((v): v is string => typeof v === "string")
        : undefined,
      suppressed_bots: Array.isArray(data.suppressed_bots)
        ? data.suppressed_bots.filter((v): v is string => typeof v === "string")
        : undefined,
      wake_suppressed_reason:
        typeof data.wake_suppressed_reason === "string" ? data.wake_suppressed_reason : null,
      auto_round_count: typeof data.auto_round_count === "number" ? data.auto_round_count : undefined,
      created_at: typeof data.created_at === "string" ? data.created_at : undefined,
    });
  });
}
