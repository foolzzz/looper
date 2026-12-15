import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

export type StakesLevel = "low" | "medium" | "high" | "critical";
export type AutonomyLevel = "L0_suggest" | "L1_confirm" | "L2_act_notify" | "L3_silent";
export type TrustOutcome = "approved" | "rejected" | "failed" | "rolled_back";
export type TriggerKind = "schedule" | "webhook";
export type WatchState =
  | "watching"
  | "triaging"
  | "waiting_gate"
  | "acting"
  | "human_takeover_paused"
  | "circuit_broken"
  | "resolved";

export interface DigitalEmployeePlaybook {
  playbook_id: string;
  manager_id: string;
  slug: string;
  title: string;
  trigger_keywords: string[];
  sop_markdown: string;
  required_tools: string[];
  stakes_level: StakesLevel;
  enabled: boolean;
  version: number;
  updated_at: string | null;
}

export interface MatchedPlaybook {
  playbook: DigitalEmployeePlaybook;
  score: number;
  matched_keywords: string[];
  rendered_markdown: string;
  truncated: boolean;
}

export interface OwnedTriggerBinding {
  binding_id: string;
  manager_id: string;
  trigger_kind: TriggerKind;
  trigger_id: string;
  created_at: string | null;
}

export interface EntityWatchRecord {
  watch_id: string;
  manager_id: string;
  entity_kind: string;
  entity_ref: string;
  state: WatchState;
  last_fingerprint: string;
  attempt_count: number;
  max_attempts: number;
  human_takeover: boolean;
  bot_allowlist: string[];
  metadata: Record<string, unknown>;
  updated_at: string | null;
  created_at: string | null;
}

export interface TrustDecision {
  effective_autonomy: AutonomyLevel;
  configured_autonomy: AutonomyLevel;
  stakes_level: StakesLevel;
  requires_gate: boolean;
  clamped_by_stakes: boolean;
  reason: string;
}

export interface TrustPolicyRecord {
  policy_id: string;
  manager_id: string;
  action_class: string;
  stakes_level: StakesLevel;
  autonomy_level: AutonomyLevel;
  consecutive_successes: number;
  consecutive_rejections: number;
  auto_demote_threshold: number;
  updated_at: string | null;
  decision: TrustDecision;
}

export interface RoleTemplateRecord {
  template_id: string;
  name: string;
  summary: string;
  posture: string;
  soul_markdown: string;
  read_only: boolean;
  playbooks: Array<{
    slug: string;
    title: string;
    trigger_keywords: string[];
    sop_markdown: string;
    required_tools: string[];
    stakes_level: StakesLevel;
  }>;
  trust_policies: Array<{
    action_class: string;
    stakes_level: StakesLevel;
    autonomy_level: AutonomyLevel;
    auto_demote_threshold: number;
  }>;
}

export interface ScratchpadTidyResult {
  manager_id: string;
  dry_run: boolean;
  batch_id: string;
  archived_count: number;
  archive_entry_ids: string[];
  kept_entry_ids: string[];
  reasons: Record<string, string>;
  total_active_before: number;
  total_active_after: number;
}

export interface ScratchpadUndoResult {
  batch_id: string;
  restored_count: number;
  restored_entry_ids: string[];
}

function isPending(result: unknown): result is V1PendingConfirmation {
  return (
    typeof result === "object"
    && result !== null
    && "status" in result
    && (result as { status?: unknown }).status === "needs_confirmation"
  );
}

function unwrap<T>(result: T | V1PendingConfirmation): T {
  if (isPending(result)) {
    throw new V1Error(202, "unavailable", result.impact || "Confirmation required");
  }
  return result;
}

export async function listPlaybooks(managerId: string, signal?: AbortSignal): Promise<DigitalEmployeePlaybook[]> {
  const res = unwrap(
    await callV1<{ playbooks: DigitalEmployeePlaybook[] }>(
      "/api/v1/digital_employees/playbooks_list",
      { manager_id: managerId },
      { signal },
    ),
  );
  return res.playbooks;
}

export async function upsertPlaybook(input: {
  manager_id: string;
  slug: string;
  title: string;
  trigger_keywords?: string[];
  sop_markdown?: string;
  required_tools?: string[];
  stakes_level?: StakesLevel;
  enabled?: boolean;
}): Promise<DigitalEmployeePlaybook> {
  const res = unwrap(
    await callV1<{ playbook: DigitalEmployeePlaybook }>(
      "/api/v1/digital_employees/playbooks_upsert",
      input,
    ),
  );
  return res.playbook;
}

export async function deletePlaybook(playbookId: string): Promise<string> {
  const res = unwrap(
    await callV1<{ deleted: string }>(
      "/api/v1/digital_employees/playbooks_delete",
      { playbook_id: playbookId },
    ),
  );
  return res.deleted;
}

export async function matchPlaybooks(input: {
  manager_id: string;
  query_text: string;
  max_playbooks?: number;
  max_chars?: number;
}): Promise<{ matches: MatchedPlaybook[]; rendered_markdown: string }> {
  return unwrap(
    await callV1<{ matches: MatchedPlaybook[]; rendered_markdown: string }>(
      "/api/v1/digital_employees/playbooks_match",
      input,
    ),
  );
}

export async function listOwnedTriggers(managerId: string, signal?: AbortSignal): Promise<OwnedTriggerBinding[]> {
  const res = unwrap(
    await callV1<{ triggers: OwnedTriggerBinding[] }>(
      "/api/v1/digital_employees/triggers_list",
      { manager_id: managerId },
      { signal },
    ),
  );
  return res.triggers;
}

export async function bindOwnedTrigger(input: {
  manager_id: string;
  trigger_kind: TriggerKind;
  trigger_id: string;
}): Promise<OwnedTriggerBinding> {
  const res = unwrap(
    await callV1<{ trigger: OwnedTriggerBinding }>(
      "/api/v1/digital_employees/triggers_bind",
      input,
    ),
  );
  return res.trigger;
}

export async function unbindOwnedTrigger(bindingId: string): Promise<string> {
  const res = unwrap(
    await callV1<{ deleted: string }>(
      "/api/v1/digital_employees/triggers_unbind",
      { binding_id: bindingId },
    ),
  );
  return res.deleted;
}

export async function listEntityWatches(managerId: string, signal?: AbortSignal): Promise<EntityWatchRecord[]> {
  const res = unwrap(
    await callV1<{ watches: EntityWatchRecord[] }>(
      "/api/v1/digital_employees/watches_list",
      { manager_id: managerId },
      { signal },
    ),
  );
  return res.watches;
}

export async function upsertEntityWatch(input: {
  manager_id: string;
  entity_kind: string;
  entity_ref: string;
  last_fingerprint?: string;
  max_attempts?: number;
  bot_allowlist?: string[];
}): Promise<EntityWatchRecord> {
  const res = unwrap(
    await callV1<{ watch: EntityWatchRecord }>(
      "/api/v1/digital_employees/watches_upsert",
      input,
    ),
  );
  return res.watch;
}

export async function transitionEntityWatch(input: {
  watch_id: string;
  target_state?: WatchState;
  fingerprint?: string;
  increment_attempt?: boolean;
  reset_attempts?: boolean;
  clear_human_takeover?: boolean;
  record_human_activity?: boolean;
  actor?: string;
  summary?: string;
  reason?: string;
}): Promise<{ watch: EntityWatchRecord; circuit_breaker_tripped: boolean }> {
  return unwrap(
    await callV1<{ watch: EntityWatchRecord; circuit_breaker_tripped: boolean }>(
      "/api/v1/digital_employees/watches_transition",
      input,
    ),
  );
}

export async function verifyWatchFingerprint(input: {
  watch_id: string;
  expected_fingerprint: string;
}): Promise<{ verified: boolean; watch_id: string; fingerprint: string; state: WatchState; action_permitted: boolean }> {
  return unwrap(
    await callV1(
      "/api/v1/digital_employees/watches_verify_fingerprint",
      input,
    ),
  );
}

export async function listTrustPolicies(managerId: string, signal?: AbortSignal): Promise<TrustPolicyRecord[]> {
  const res = unwrap(
    await callV1<{ policies: TrustPolicyRecord[] }>(
      "/api/v1/digital_employees/trust_list",
      { manager_id: managerId },
      { signal },
    ),
  );
  return res.policies;
}

export async function setTrustPolicy(input: {
  manager_id: string;
  action_class: string;
  stakes_level?: StakesLevel;
  autonomy_level?: AutonomyLevel;
  auto_demote_threshold?: number;
}): Promise<TrustPolicyRecord> {
  const res = unwrap(
    await callV1<{ policy: TrustPolicyRecord }>(
      "/api/v1/digital_employees/trust_set",
      input,
    ),
  );
  return res.policy;
}

export async function recordTrustOutcome(input: {
  manager_id: string;
  action_class: string;
  outcome: TrustOutcome;
}): Promise<{
  policy: TrustPolicyRecord;
  outcome: TrustOutcome;
  previous_autonomy: AutonomyLevel;
  new_autonomy: AutonomyLevel;
  demoted: boolean;
  promotion_eligible: boolean;
  reason: string;
}> {
  return unwrap(
    await callV1(
      "/api/v1/digital_employees/trust_record_outcome",
      input,
    ),
  );
}

export async function listRoleTemplates(signal?: AbortSignal): Promise<RoleTemplateRecord[]> {
  const res = unwrap(
    await callV1<{ templates: RoleTemplateRecord[] }>(
      "/api/v1/digital_employees/role_templates_list",
      {},
      { signal },
    ),
  );
  return res.templates;
}

export async function applyRoleTemplate(input: {
  manager_id: string;
  template_id: string;
}): Promise<{
  manager_id: string;
  template: RoleTemplateRecord;
  playbooks: DigitalEmployeePlaybook[];
  trust_policies: TrustPolicyRecord[];
}> {
  return unwrap(
    await callV1(
      "/api/v1/digital_employees/apply_role_template",
      input,
    ),
  );
}

export async function runScratchpadTidy(input: {
  manager_id: string;
  max_active?: number;
  stale_days?: number;
  dry_run?: boolean;
}): Promise<ScratchpadTidyResult> {
  return unwrap(
    await callV1<ScratchpadTidyResult>(
      "/api/v1/digital_employees/scratchpad_tidy",
      input,
    ),
  );
}

export async function undoScratchpadTidy(input: {
  batch_id: string;
  manager_id?: string;
}): Promise<ScratchpadUndoResult> {
  return unwrap(
    await callV1<ScratchpadUndoResult>(
      "/api/v1/digital_employees/scratchpad_undo",
      input,
    ),
  );
}
