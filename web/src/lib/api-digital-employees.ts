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

export interface EntityWatchFingerprintVerifyResult {
  verified: boolean;
  watch_id: string;
  fingerprint: string;
  state: WatchState;
  action_permitted: boolean;
}

export interface EntityWatchPollItem {
  watch_id: string;
  entity_ref: string;
  status: "changed" | "unchanged" | "resolved" | "human_takeover_paused" | "skipped" | "error";
  changed: boolean;
  state: string;
  dispatched_events: number;
  next_interval_seconds: number | null;
  next_poll_at: string | null;
  reason: string | null;
}

export interface EntityWatchPollSummary {
  polled: number;
  changed: number;
  resolved: number;
  paused: number;
  skipped: number;
  errors: number;
  results: EntityWatchPollItem[];
}

export async function verifyWatchFingerprint(input: {
  watch_id: string;
  expected_fingerprint: string;
}): Promise<EntityWatchFingerprintVerifyResult> {
  return unwrap(
    await callV1<EntityWatchFingerprintVerifyResult>(
      "/api/v1/digital_employees/watches_verify_fingerprint",
      input,
    ),
  );
}

export async function verifyEntityWatchFingerprint(
  watchId: string,
  expectedFingerprint: string,
): Promise<EntityWatchFingerprintVerifyResult> {
  return verifyWatchFingerprint({
    watch_id: watchId,
    expected_fingerprint: expectedFingerprint,
  });
}

export async function pollEntityWatchesNow(managerId?: string): Promise<EntityWatchPollSummary> {
  const payload: Record<string, unknown> = { force: true };
  if (managerId && managerId.trim()) {
    payload.manager_id = managerId.trim();
  }
  return unwrap(
    await callV1<EntityWatchPollSummary>(
      "/api/v1/digital_employees/watches_poll",
      payload,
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

// --- DE-4: Inter-Employee Collaboration, Quiet Ledger Heartbeat, Connector Vault & Rule of Three ---

export type CollabKind = "question" | "handoff" | "status";
export type CallerTier = "operator" | "manager" | "planner" | "worker";
export type CollabState = "open" | "answered" | "accepted" | "rejected" | "logged";
export type ActionPolicy = "allow" | "ask" | "off";
export type ConnectorAuthDecision = "allow" | "ask" | "deny";
export type HeartbeatOutcome = "HEARTBEAT_OK" | "ESCALATED";

export interface EmployeeCollabRequestRecord {
  collab_id: string;
  from_manager_id: string;
  to_manager_id: string;
  collab_kind: CollabKind;
  caller_tier: CallerTier;
  hop_depth: number;
  subject: string;
  payload: Record<string, unknown>;
  effective_capabilities: string[];
  state: CollabState;
  response_text: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface EmployeeCollabSendResult {
  request: EmployeeCollabRequestRecord;
  wakes_target: boolean;
  effective_capabilities: string[];
}

export interface HostConnectorCredentialRecord {
  credential_id: string;
  connector_kind: string;
  display_name: string;
  secret_digest: string;
  secret_hint: string;
  allowed_managers: string[];
  action_policy: ActionPolicy;
  rotated_at: string | null;
  created_at: string | null;
}

export interface ConnectorAuthorizeResult {
  credential_id: string;
  manager_id: string;
  decision: ConnectorAuthDecision;
  reason: string;
  credential: HostConnectorCredentialRecord;
}

export interface EscalatedLedgerItemRecord {
  item_id: string;
  manager_id: string | null;
  title: string;
  status: string;
  severity: string;
  breach_reason: string;
  age_hours: number;
  overdue_hours: number;
  due_at: string | null;
}

export interface LedgerHeartbeatRunResult {
  run_id: string | null;
  manager_id: string | null;
  outcome: HeartbeatOutcome;
  notify: boolean;
  checked_at: string;
  scanned_count: number;
  due_count: number;
  escalated_count: number;
  sla_hours: number;
  escalated: EscalatedLedgerItemRecord[];
}

export interface LedgerHeartbeatRunRecord {
  run_id: string;
  manager_id: string | null;
  checked_at: string | null;
  due_count: number;
  escalated_count: number;
  outcome: HeartbeatOutcome;
  details: Record<string, unknown>;
}

export interface RuleOfThreeCandidateRecord {
  manager_id: string;
  target_kind: string;
  normalized_tag: string;
  count: number;
  threshold: number;
  recommendation: string;
  status_breakdown: Record<string, number>;
  proposal_ids: string[];
  sample_titles: string[];
  latest_updated_at: string | null;
}

export interface RuleOfThreeResult {
  threshold: number;
  scanned_count: number;
  candidates: RuleOfThreeCandidateRecord[];
}

export async function listCollabRequests(
  managerId: string,
  signal?: AbortSignal,
  filters?: { collab_kind?: CollabKind; state?: CollabState; limit?: number },
): Promise<EmployeeCollabRequestRecord[]> {
  const res = unwrap(
    await callV1<{ requests: EmployeeCollabRequestRecord[] }>(
      "/api/v1/employee_collab/list",
      { manager_id: managerId, ...filters },
      { signal },
    ),
  );
  return res.requests;
}

export async function sendCollabRequest(input: {
  from_manager_id: string;
  to_manager_id: string;
  collab_kind: CollabKind;
  caller_tier: CallerTier;
  subject: string;
  hop_depth?: number;
  payload?: Record<string, unknown>;
  from_capabilities?: string[];
  to_capabilities?: string[];
}): Promise<EmployeeCollabSendResult> {
  return unwrap(
    await callV1<EmployeeCollabSendResult>(
      "/api/v1/employee_collab/send",
      input,
    ),
  );
}

export async function respondCollabRequest(input: {
  collab_id: string;
  state: "answered" | "accepted" | "rejected";
  response_text?: string;
}): Promise<EmployeeCollabRequestRecord> {
  const res = unwrap(
    await callV1<{ request: EmployeeCollabRequestRecord }>(
      "/api/v1/employee_collab/respond",
      input,
    ),
  );
  return res.request;
}

export async function listConnectorCredentials(
  signal?: AbortSignal,
  filters?: { connector_kind?: string; manager_id?: string; limit?: number },
): Promise<HostConnectorCredentialRecord[]> {
  const res = unwrap(
    await callV1<{ credentials: HostConnectorCredentialRecord[] }>(
      "/api/v1/connector_vault/list",
      filters ?? {},
      { signal },
    ),
  );
  return res.credentials;
}

export async function upsertConnectorCredential(input: {
  credential_id?: string;
  connector_kind: string;
  display_name: string;
  secret: string;
  allowed_managers?: string[];
  action_policy?: ActionPolicy;
}): Promise<HostConnectorCredentialRecord> {
  const res = unwrap(
    await callV1<{ credential: HostConnectorCredentialRecord }>(
      "/api/v1/connector_vault/upsert",
      input,
    ),
  );
  return res.credential;
}

export async function deleteConnectorCredential(credentialId: string): Promise<HostConnectorCredentialRecord> {
  const res = unwrap(
    await callV1<{ deleted: HostConnectorCredentialRecord }>(
      "/api/v1/connector_vault/delete",
      { credential_id: credentialId },
    ),
  );
  return res.deleted;
}

export async function authorizeConnectorCredential(input: {
  credential_id: string;
  manager_id: string;
}): Promise<ConnectorAuthorizeResult> {
  return unwrap(
    await callV1<ConnectorAuthorizeResult>(
      "/api/v1/connector_vault/authorize",
      input,
    ),
  );
}

export async function runLedgerHeartbeat(input: {
  manager_id?: string | null;
  sla_hours?: number;
  persist?: boolean;
}): Promise<LedgerHeartbeatRunResult> {
  return unwrap(
    await callV1<LedgerHeartbeatRunResult>(
      "/api/v1/ledger_heartbeat/run",
      input,
    ),
  );
}

export async function listLedgerHeartbeatHistory(
  managerId: string,
  signal?: AbortSignal,
  filters?: { outcome?: HeartbeatOutcome; limit?: number },
): Promise<LedgerHeartbeatRunRecord[]> {
  const res = unwrap(
    await callV1<{ runs: LedgerHeartbeatRunRecord[] }>(
      "/api/v1/ledger_heartbeat/history",
      { manager_id: managerId, ...filters },
      { signal },
    ),
  );
  return res.runs;
}

export async function detectRuleOfThree(input: {
  manager_id?: string;
  target_kind?: LearningTargetKind;
  threshold?: number;
  limit?: number;
}): Promise<RuleOfThreeResult> {
  return unwrap(
    await callV1<RuleOfThreeResult>(
      "/api/v1/learning_proposals/rule_of_three",
      input,
    ),
  );
}

// --- W16-B: Oncall 30s Three-Diagnostics War-Room, Pre-Meeting Brief & Portable Blueprint ---

export interface DegradedSourceRecord {
  source: string;
  reason: string;
}

export interface WarRoomRepeatPattern {
  incident_id: string;
  component: string;
  dedup_key: string;
  occurrences: number;
  severity: string;
  summary: string;
}

export interface WarRoomAuthenticity {
  verdict: "confirmed_incident" | "elevated_signal" | "no_active_alerts";
  active_incident_count: number;
  recent_incident_count: number;
  open_incident_count: number;
  acknowledged_incident_count: number;
  critical_or_error_count: number;
  severity_breakdown: Record<string, number>;
  source_breakdown: Record<string, number>;
  repeat_patterns: WarRoomRepeatPattern[];
  summary: string;
}

export interface WarRoomBlastRadius {
  severity_tier: "P0" | "P1" | "P2" | "P3";
  affected_projects: Array<{
    project_id: string;
    project_name: string;
    failed_count: number;
    blocked_count: number;
  }>;
  affected_components: string[];
  affected_watches: Array<{
    watch_id: string;
    entity_kind: string;
    entity_ref: string;
    state: string;
    attempt_count: number;
    max_attempts: number;
    human_takeover: boolean;
  }>;
  affected_tasks: Array<{
    task_id: string;
    title: string;
    status: string;
    project_id: string;
    project_name: string;
    fail_kind: string;
    error: string;
  }>;
  summary: string;
}

export interface WarRoomHypothesis {
  rank: number;
  confidence: "high" | "medium" | "low";
  category: string;
  title: string;
  evidence: string[];
  refs: string[];
}

export interface WarRoomStopLossAction {
  priority: "P0" | "P1" | "P2" | "P3";
  action_type: string;
  title: string;
  detail: string;
  target_ref: string;
  requires_confirmation: boolean;
}

export interface WarRoomResult {
  generated_at: string;
  elapsed_ms: number;
  budget_seconds: number;
  partial: boolean;
  degraded_sources: DegradedSourceRecord[];
  manager_id: string | null;
  project_id: string | null;
  symptom: string;
  lookback_hours: number;
  authenticity: WarRoomAuthenticity;
  blast_radius: WarRoomBlastRadius;
  root_cause_hypotheses: WarRoomHypothesis[];
  stop_loss_actions: WarRoomStopLossAction[];
  markdown: string;
}

export interface MeetingBriefResult {
  generated_at: string;
  title: string;
  topic: string;
  manager_id: string | null;
  project_id: string | null;
  participants: string[];
  lookback_hours: number;
  headline: string;
  recent_progress: string[];
  open_risks: string[];
  decisions_needed: string[];
  suggested_questions: string[];
  correlated_counts: {
    tasks: number;
    watches: number;
    incidents: number;
    ledger_items: number;
  };
  partial: boolean;
  degraded_sources: DegradedSourceRecord[];
  markdown: string;
}

export interface BlueprintRedactionSummary {
  redacted_count: number;
  categories: string[];
}

export interface BlueprintExportResult {
  blueprint: Record<string, unknown>;
  filename: string;
  sha256: string;
  redaction_summary: BlueprintRedactionSummary;
}

export interface BlueprintDiffItem {
  kind: string;
  key: string;
  summary: string;
  before?: unknown;
  after?: unknown;
}

export interface BlueprintImportResult {
  dry_run: boolean;
  applied: boolean;
  target_employee_id: string;
  schema_version: string;
  sha256: string;
  diff: {
    added: BlueprintDiffItem[];
    updated: BlueprintDiffItem[];
    unchanged: BlueprintDiffItem[];
  };
  warnings: string[];
  rollback_snapshot_id: string | null;
}

export interface BlueprintRollbackResult {
  snapshot_id: string;
  employee_id: string;
  restored_playbooks: string[];
  removed_playbooks: string[];
  restored_trust_policies: string[];
  restored_employee_fields: string[];
}

export async function generateWarRoom(input: {
  manager_id?: string;
  project_id?: string;
  symptom?: string;
  lookback_hours?: number;
  timeout_seconds?: number;
}): Promise<WarRoomResult> {
  return unwrap(
    await callV1<WarRoomResult>(
      "/api/v1/digital_employees/generate_warroom",
      input,
    ),
  );
}

export async function generateMeetingBrief(input: {
  title?: string;
  topic?: string;
  manager_id?: string;
  project_id?: string;
  participants?: string[];
  lookback_hours?: number;
}): Promise<MeetingBriefResult> {
  return unwrap(
    await callV1<MeetingBriefResult>(
      "/api/v1/digital_employees/generate_meeting_brief",
      input,
    ),
  );
}

export async function exportEmployeeBlueprint(input: {
  employee_id: string;
}): Promise<BlueprintExportResult> {
  return unwrap(
    await callV1<BlueprintExportResult>(
      "/api/v1/digital_employees/blueprint_export",
      input,
    ),
  );
}

export async function importEmployeeBlueprint(input: {
  blueprint_json: string | Record<string, unknown>;
  target_employee_id?: string;
  dry_run?: boolean;
  apply_watch_templates?: boolean;
}): Promise<BlueprintImportResult> {
  return unwrap(
    await callV1<BlueprintImportResult>(
      "/api/v1/digital_employees/blueprint_import",
      input,
    ),
  );
}

export async function rollbackEmployeeBlueprint(input: {
  snapshot_id: string;
}): Promise<BlueprintRollbackResult> {
  return unwrap(
    await callV1<BlueprintRollbackResult>(
      "/api/v1/digital_employees/blueprint_rollback",
      input,
    ),
  );
}

export type SoulAssemblyAudience = "operator" | "group" | "client";
export type SoulAssemblyEnvelope = "system_prompt" | "turn_context" | "autonomy";
export type SoulAssemblyLayerStatus = "active" | "standby" | "omitted";

export interface SoulAssemblyLayer {
  layer_id: string;
  order: number;
  envelope: SoulAssemblyEnvelope;
  title_zh: string;
  title_en: string;
  source: string;
  status: SoulAssemblyLayerStatus;
  status_reason: string;
  status_reason_zh?: string;
  status_reason_en?: string;
  chars: number;
  sha256: string;
  edit_target: string;
  default_expanded: boolean;
  content: string;
}

export interface SoulAssemblyPlaybookIndexItem {
  playbook_id: string;
  slug: string;
  title: string;
  trigger_keywords: string[];
  stakes_level: StakesLevel;
  enabled: boolean;
  sop_chars: number;
}

export interface SoulAssemblyBudget {
  system_prompt_chars: number;
  initial_turn_context_chars: number;
  triggered_playbooks_chars: number;
  total_initial_chars: number;
  estimated_tokens: number;
  core_soul_chars: number;
  recommended_soul_max_chars: number;
  needs_prompt_diet: boolean;
}

export interface SoulAssemblyEmployeeMeta {
  manager_id: string;
  name: string;
  description: string;
  builtin: boolean;
  enabled: boolean;
  tools: string;
  task_scope: string;
  task_policy: string;
  routing_mode: string;
  routing_aliases: string[];
  routing_hint: string;
  routing_priority: number;
  access_scope: string;
  default_scope_id: string | null;
  profile_id: string | null;
  profile_name: string;
  runtime: string;
  model: string;
  system_prompt_mode: string;
  profile_warning: string;
  active_watches: number;
  enabled_playbooks: number;
  mounted_installs: number;
}

export interface SoulAssemblyResult {
  employee: SoulAssemblyEmployeeMeta;
  audience: SoulAssemblyAudience;
  sample_message: string;
  budget: SoulAssemblyBudget;
  layers: SoulAssemblyLayer[];
  playbook_index: SoulAssemblyPlaybookIndexItem[];
  matched_playbooks: MatchedPlaybook[];
  soul_markdown: string;
}

export async function fetchEmployeeSoulAssembly(
  input: {
    manager_id: string;
    audience?: SoulAssemblyAudience;
    sample_message?: string;
    max_playbooks?: number;
    max_playbook_chars?: number;
  },
  signal?: AbortSignal,
): Promise<SoulAssemblyResult> {
  return unwrap(
    await callV1<SoulAssemblyResult>(
      "/api/v1/digital_employees/soul_assembly",
      input,
      { signal },
    ),
  );
}

export interface SplitToBackofficeRequest {
  target_key: string;
  target_name?: string;
  secretary_name?: string;
  keep_template_keys?: string[];
  move_templates?: boolean;
  move_playbooks?: boolean;
  move_bindings_and_rules?: boolean;
  enable_delegation?: boolean;
  dry_run?: boolean;
}

export interface SplitToBackofficeResult {
  dry_run: boolean;
  secretary_id: string;
  secretary_name: string;
  target_manager_id: string;
  target_name: string;
  reactivated_deleted: boolean;
  moved_templates: string[];
  moved_playbooks: string[];
  moved_chat_bindings: number;
  moved_routing_rules: number;
  moved_triggers: number;
  moved_watches: number;
  moved_ledger_items: number;
  delegation_enabled: boolean;
}

export async function splitToBackoffice(
  req: SplitToBackofficeRequest,
): Promise<SplitToBackofficeResult> {
  return unwrap(
    await callV1<SplitToBackofficeResult>(
      "/api/v1/digital_employees/split_to_backoffice",
      req,
    ),
  );
}
