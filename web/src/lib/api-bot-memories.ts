import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

function unwrap<T>(res: T | V1PendingConfirmation): T {
  if (res && typeof res === "object" && "pending" in res) {
    throw new V1Error(409, "conflict", "Unexpected confirmation requirement.");
  }
  return res as T;
}

export interface BotMemorySummary {
  bot_id: string;
  doc_key: string;
  tier: string;
  sha256: string;
  version: number;
  chars: number;
  line_count: number;
  updated_at: string | null;
}

export interface BotMemoryDoc extends BotMemorySummary {
  content: string;
  writers: Record<string, unknown>;
  tombstones: Array<Record<string, unknown>>;
  last_write_at: string | null;
}

export interface BotMemoryHistoryEntry {
  bot_id: string;
  doc_key: string;
  version: number;
  batch_id: string | null;
  prev_sha256: string;
  new_sha256: string;
  actor: string;
  source_session: string | null;
  reason: string;
  guardrail_events: Array<Record<string, unknown>>;
  undone_at: string | null;
  created_at: string | null;
}

export interface BotMemoryListResponse {
  bot_id: string;
  mirror_dir: string;
  documents: BotMemorySummary[];
}

export interface BotMemoryGetResponse {
  exists: boolean;
  document: BotMemoryDoc;
  history: BotMemoryHistoryEntry[];
}

export interface BotMemoryUpdateResponse {
  document: BotMemoryDoc;
  guardrail_events: Array<Record<string, unknown>>;
}

export interface BotMemoryUndoResponse {
  restored_documents: BotMemoryDoc[];
  undone_batch_id: string | null;
}

export interface BotMemoryTidyResponse {
  bot_id: string;
  dry_run: boolean;
  applied: boolean;
  batch_id: string | null;
  actions: Array<Record<string, unknown>>;
  skipped_actions: Array<Record<string, unknown>>;
  removed_lines: number;
  total_lines_before: number;
  reason: string;
}

export interface BotMemoryConvergeResponse {
  migrated_specialists: number;
  migrated_lessons: number;
  migrated_scratchpads: number;
  bots_updated: string[];
}

export async function listBotMemories(botId: string, reconcileMirror = true): Promise<BotMemoryListResponse> {
  return unwrap(
    await callV1<BotMemoryListResponse>("/api/v1/bots/memories/list", {
      bot_id: botId,
      reconcile_mirror: reconcileMirror,
    }),
  );
}

export async function getBotMemory(
  botId: string,
  docKey: string,
  historyLimit = 30,
  reconcileMirror = true,
): Promise<BotMemoryGetResponse> {
  return unwrap(
    await callV1<BotMemoryGetResponse>("/api/v1/bots/memories/get", {
      bot_id: botId,
      doc_key: docKey,
      history_limit: historyLimit,
      reconcile_mirror: reconcileMirror,
    }),
  );
}

export async function updateBotMemory(params: {
  bot_id: string;
  doc_key: string;
  content: string;
  expected_version?: number | null;
  expected_sha256?: string | null;
  reason?: string;
}): Promise<BotMemoryUpdateResponse> {
  return unwrap(await callV1<BotMemoryUpdateResponse>("/api/v1/bots/memories/update", params));
}

export async function undoBotMemory(params: {
  bot_id: string;
  doc_key?: string;
  target_version?: number;
  batch_id?: string;
  reason?: string;
}): Promise<BotMemoryUndoResponse> {
  return unwrap(await callV1<BotMemoryUndoResponse>("/api/v1/bots/memories/undo", params));
}

export async function runBotMemoryTidy(params: {
  bot_id: string;
  dry_run?: boolean;
  force?: boolean;
}): Promise<BotMemoryTidyResponse> {
  return unwrap(await callV1<BotMemoryTidyResponse>("/api/v1/bots/memories/tidy", params));
}

export async function convergeBotMemories(botId?: string): Promise<BotMemoryConvergeResponse> {
  return unwrap(
    await callV1<BotMemoryConvergeResponse>(
      "/api/v1/bots/memories/converge",
      botId ? { bot_id: botId } : {},
    ),
  );
}
