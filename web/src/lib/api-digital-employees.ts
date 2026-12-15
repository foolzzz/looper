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

export type InboundSourceKind = "channel" | "webhook" | "github" | "schedule" | "message_stream";
export type InboundEventDecision =
  | "dispatched"
  | "deduped"
  | "self_loop_ignored"
  | "bot_filtered"
  | "human_takeover_paused"
  | "unmatched";

export interface InboundEventLogRecord {
  event_id: string;
  dedupe_key: string;
  source_kind: InboundSourceKind;
  source_ref: string;
  subject_key: string;
  author_id: string;
  is_self_bot: boolean;
  routed_manager_id: string | null;
  watch_id: string | null;
  decision: InboundEventDecision;
  payload_summary: Record<string, unknown>;
  created_at: string | null;
}

export interface InboundDispatchResult {
  decision: InboundEventDecision;
  deduped: boolean;
  event: InboundEventLogRecord;
  routed_manager_id: string | null;
  watch: EntityWatchRecord | null;
  effective_capabilities: string[];
  reason: string;
}

export type LearningTargetKind = "playbook" | "knowledge_note" | "routing_rule";
export type LearningProposalStatus = "pending" | "approved" | "rejected" | "applied";
export type LearningProposalDecision = "approve" | "reject";

export interface LearningProposalRecord {
  proposal_id: string;
  manager_id: string;
  target_kind: LearningTargetKind;
  target_ref: string;
  title: string;
  rationale: string;
  base_sha256: string;
  proposed_diff: string;
  proposed_content: string;
  status: LearningProposalStatus;
  reviewer_note: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface LearningProposalDecideResult {
  proposal: LearningProposalRecord;
  applied_playbook: DigitalEmployeePlaybook | null;
  ready_for_vault_apply: boolean;
  verified_base_sha256: string;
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

export async function listInboundEvents(
  managerId: string,
  signal?: AbortSignal,
  filters?: { source_kind?: InboundSourceKind; decision?: InboundEventDecision; limit?: number },
): Promise<InboundEventLogRecord[]> {
  const res = unwrap(
    await callV1<{ events: InboundEventLogRecord[] }>(
      "/api/v1/inbound_bus/events_list",
      { manager_id: managerId, ...filters },
      { signal },
    ),
  );
  return res.events;
}

export async function ingestInboundEvent(input: {
  source_kind: InboundSourceKind;
  dedupe_key: string;
  source_ref?: string;
  subject_key?: string;
  author_id?: string;
  is_bot?: boolean;
  is_human_takeover_signal?: boolean;
  routed_manager_id?: string | null;
  entity_kind?: string;
  entity_ref?: string;
  fingerprint?: string;
  title?: string;
  body?: string;
  payload_summary?: Record<string, unknown>;
  manager_capabilities?: string[];
  source_capability_ceiling?: string[];
  bot_identities?: string[];
}): Promise<InboundDispatchResult> {
  return unwrap(
    await callV1<InboundDispatchResult>(
      "/api/v1/inbound_bus/ingest",
      input,
    ),
  );
}

export async function ingestGitHubEvent(input: {
  event_type: string;
  payload: Record<string, unknown>;
  delivery_id?: string;
  signature_header?: string;
  webhook_secret?: string;
  raw_body?: string;
  fingerprint_scope?: string;
  routed_manager_id?: string | null;
  manager_capabilities?: string[];
  source_capability_ceiling?: string[];
  bot_identities?: string[];
}): Promise<InboundDispatchResult> {
  return unwrap(
    await callV1<InboundDispatchResult>(
      "/api/v1/inbound_bus/github_ingest",
      input,
    ),
  );
}

export async function listLearningProposals(
  managerId: string,
  signal?: AbortSignal,
  filters?: { target_kind?: LearningTargetKind; status?: LearningProposalStatus; limit?: number },
): Promise<LearningProposalRecord[]> {
  const res = unwrap(
    await callV1<{ proposals: LearningProposalRecord[] }>(
      "/api/v1/learning_proposals/list",
      { manager_id: managerId, ...filters },
      { signal },
    ),
  );
  return res.proposals;
}

export async function createLearningProposal(input: {
  manager_id: string;
  target_kind: LearningTargetKind;
  target_ref: string;
  title: string;
  rationale?: string;
  current_content?: string;
  proposed_content: string;
}): Promise<LearningProposalRecord> {
  const res = unwrap(
    await callV1<{ proposal: LearningProposalRecord }>(
      "/api/v1/learning_proposals/create",
      input,
    ),
  );
  return res.proposal;
}

export async function decideLearningProposal(input: {
  proposal_id: string;
  decision: LearningProposalDecision;
  reviewer_note?: string;
  current_content?: string;
}): Promise<LearningProposalDecideResult> {
  return unwrap(
    await callV1<LearningProposalDecideResult>(
      "/api/v1/learning_proposals/decide",
      input,
    ),
  );
}
