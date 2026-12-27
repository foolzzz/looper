import { callV1, type V1Options, type V1PendingConfirmation } from "@/lib/v1";
import type { ManagerInfo } from "@/lib/api";

function isPendingConfirmation(value: unknown): value is V1PendingConfirmation {
  return Boolean(
    value
    && typeof value === "object"
    && "confirmation_id" in value
    && (value as { status?: unknown }).status === "confirmation_required",
  );
}

async function postV1<T>(path: string, body: unknown, options?: V1Options): Promise<T> {
  const result = await callV1<T>(path, body, options);
  if (isPendingConfirmation(result)) {
    throw new Error(result.impact || "Unexpected confirmation requirement.");
  }
  return result;
}

export interface TrackCFeatureFlags {
  inline_visuals_enabled: boolean;
  chat_onboarding_enabled: boolean;
}

export interface SoulDraftRecord {
  draft_id: string;
  bot_id: string;
  bot_name: string;
  mission: string;
  proposed_soul: string;
  diff_preview: string;
  created_at: string;
}

export interface SetupCardAction {
  type: "inline_api" | "navigate";
  operation: string;
  target_hash: string;
  payload_preview: Record<string, unknown>;
}

export interface SetupCardRecord {
  card_id: string;
  kind: "connect_channel" | "bind_project" | "enable_vault_read" | "install_skill";
  title_zh: string;
  title_en: string;
  summary_zh: string;
  summary_en: string;
  action: SetupCardAction;
}

export interface BotOnboardingStateView {
  bot_id: string;
  inline_visuals_enabled: boolean;
  chat_onboarding_enabled: boolean;
  onboarding_state: string;
  goal: string;
  soul_draft: SoulDraftRecord | null;
  setup_cards: SetupCardRecord[];
}

export interface QuickCreateBotResponse {
  manager: ManagerInfo;
  onboarding_state: string;
  work_hash: string;
}

export interface ApplySoulDraftResponse {
  bot_id: string;
  onboarding_state: string;
  applied: boolean;
  soul_version: number;
  soul_sha256: string;
  guardrail_events: Record<string, unknown>[];
}

export async function fetchOnboardingSettings(signal?: AbortSignal): Promise<TrackCFeatureFlags> {
  return postV1<TrackCFeatureFlags>("/api/v1/onboarding/settings_get", {}, { signal });
}

export async function updateOnboardingSettings(
  body: Partial<TrackCFeatureFlags>,
): Promise<TrackCFeatureFlags> {
  return postV1<TrackCFeatureFlags>("/api/v1/onboarding/settings_update", body);
}

export async function fetchBotOnboardingState(
  botId: string,
  missingSkills?: string[],
  signal?: AbortSignal,
): Promise<BotOnboardingStateView> {
  return postV1<BotOnboardingStateView>(
    "/api/v1/onboarding/state_get",
    missingSkills && missingSkills.length > 0
      ? { bot_id: botId, missing_skills: missingSkills }
      : { bot_id: botId },
    { signal },
  );
}

export async function quickCreateBot(body: {
  goal: string;
  name?: string | null;
  key?: string | null;
  icon?: string | null;
  profile_id?: string | null;
}): Promise<QuickCreateBotResponse> {
  return postV1<QuickCreateBotResponse>("/api/v1/onboarding/quick_create_bot", body);
}

export async function generateSoulDraft(body: {
  bot_id: string;
  task_summary?: string;
  conversation_excerpt?: string;
  force?: boolean;
}): Promise<{
  bot_id: string;
  generated: boolean;
  reason: string;
  onboarding_state: string;
  soul_draft: SoulDraftRecord | null;
}> {
  return postV1("/api/v1/onboarding/generate_soul_draft", body);
}

export async function applySoulDraft(body: {
  bot_id: string;
  draft_id?: string | null;
  content?: string | null;
}): Promise<ApplySoulDraftResponse> {
  return postV1<ApplySoulDraftResponse>("/api/v1/onboarding/apply_soul_draft", body);
}

export async function dismissSoulDraft(body: {
  bot_id: string;
  draft_id?: string | null;
}): Promise<{ bot_id: string; onboarding_state: string; dismissed: boolean }> {
  return postV1("/api/v1/onboarding/dismiss_soul_draft", body);
}

export async function dismissSetupCard(body: {
  bot_id: string;
  card_id: string;
}): Promise<{ bot_id: string; card_id: string; dismissed_card_ids: string[] }> {
  return postV1("/api/v1/onboarding/dismiss_setup_card", body);
}
