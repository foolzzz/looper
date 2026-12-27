import { callV1, confirmV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

// --- Shared error helpers ---

/** True when an M1 domain endpoint is disabled, forbidden, or absent on an older server. */
export function isFeatureUnavailableError(error: unknown): boolean {
  if (!(error instanceof V1Error)) return false;
  if (error.status === 403 || error.status === 404) return true;
  if (error.code === "not_found" || error.code === "forbidden") return true;
  return false;
}

/** True when an optimistic-locking write failed because the work item version advanced. */
export function isVersionConflictError(error: unknown): boolean {
  return error instanceof V1Error && error.status === 409 && error.details?.reason === "version_mismatch";
}

function unwrapImmediate<T>(result: T | V1PendingConfirmation): T {
  if (result && typeof result === "object" && "status" in result && result.status === "needs_confirmation") {
    throw new V1Error(202, "unavailable", "The server asked to confirm this request.");
  }
  return result as T;
}

// --- Track A: Work Items & Needs You ---

export type WorkItemStatus = "planned" | "in_progress" | "waiting" | "needs_you" | "done" | "cancelled";
export type WorkItemPriority = "low" | "normal" | "high" | "urgent";

export interface WorkItemAskOption {
  key: string;
  label: string;
  description?: string | null;
}

export interface WorkItemAsk {
  id: string;
  question: string;
  options: WorkItemAskOption[];
  recommended_index?: number | null;
  multi_select?: boolean;
  allow_free_text?: boolean;
}

export interface WorkItemAnswerInput {
  ask_id: string;
  selected?: string[] | string | null;
  free_text?: string | null;
}

export interface WorkItemAnswerRecord {
  ask_id: string;
  selected: string[];
  free_text: string;
}

export interface WorkItem {
  item_id: string;
  title: string;
  summary: string;
  status: WorkItemStatus;
  priority: WorkItemPriority;
  manager_id: string;
  project_id: string | null;
  session_key: string | null;
  worker_dispatch_id: string | null;
  source_kind: string | null;
  source_ref: string | null;
  asks: WorkItemAsk[];
  answers: WorkItemAnswerRecord[];
  needs_you_since: string | null;
  wake_source_kind: string | null;
  wake_source_id: string | null;
  wake_at: string | null;
  wake_reason: string;
  wake_fired_at: string | null;
  version: number;
  created_by: string;
  created_at: string | null;
  updated_at: string | null;
  closed_at: string | null;
}

export interface WorkItemEvent {
  event_id: number;
  item_id: string;
  event_type: string;
  actor_kind: string;
  actor_id: string;
  via: string;
  from_status: string | null;
  to_status: string | null;
  payload: Record<string, unknown>;
  created_at: string | null;
}

export interface WorkItemLink {
  link_id: number;
  item_id: string;
  target_kind: string;
  target_ref: string;
  relation: string;
  metadata: Record<string, unknown>;
  created_at: string | null;
}

export interface WorkItemListResult {
  items: WorkItem[];
  total: number;
  next_cursor: string | null;
}

export interface WorkItemDetailResult {
  item: WorkItem;
  events?: WorkItemEvent[];
  links?: WorkItemLink[];
}

export interface WorkItemAnswerResult {
  item: WorkItem;
  event: WorkItemEvent;
  woke: boolean;
}

export async function listWorkItems(
  params: {
    status?: WorkItemStatus[];
    manager_id?: string | null;
    project_id?: string | null;
    needs_you_only?: boolean;
    limit?: number;
    cursor?: string | null;
  } = {},
  signal?: AbortSignal,
): Promise<WorkItemListResult> {
  return unwrapImmediate(await callV1<WorkItemListResult>("/api/v1/work_items/list", params, { signal }));
}

export async function getWorkItem(
  item_id: string,
  options: { include_events?: boolean; include_links?: boolean; signal?: AbortSignal } = {},
): Promise<WorkItemDetailResult> {
  const { signal, ...rest } = options;
  return unwrapImmediate(
    await callV1<WorkItemDetailResult>("/api/v1/work_items/get", { item_id, ...rest }, { signal }),
  );
}

export async function answerWorkItem(
  item_id: string,
  answers: WorkItemAnswerInput[],
  options: {
    expected_version?: number | null;
    next_status?: "in_progress" | "done" | "cancelled";
    via?: string;
    signal?: AbortSignal;
  } = {},
): Promise<WorkItemAnswerResult> {
  const { signal, ...rest } = options;
  return unwrapImmediate(
    await callV1<WorkItemAnswerResult>(
      "/api/v1/work_items/answer",
      { item_id, answers, via: rest.via ?? "dashboard", ...rest },
      { signal },
    ),
  );
}

export async function doneWorkItem(
  item_id: string,
  options: { expected_version?: number | null; resolution?: string; signal?: AbortSignal } = {},
): Promise<{ item: WorkItem; event: WorkItemEvent }> {
  const { signal, ...rest } = options;
  return unwrapImmediate(
    await callV1<{ item: WorkItem; event: WorkItemEvent }>("/api/v1/work_items/done", { item_id, ...rest }, { signal }),
  );
}

export async function cancelWorkItem(
  item_id: string,
  options: { expected_version?: number | null; reason?: string; signal?: AbortSignal } = {},
): Promise<{ item: WorkItem; event: WorkItemEvent }> {
  const { signal, ...rest } = options;
  return unwrapImmediate(
    await callV1<{ item: WorkItem; event: WorkItemEvent }>("/api/v1/work_items/cancel", { item_id, ...rest }, { signal }),
  );
}

// --- Track B: Event Automations & watch-pr ---

export type AutomationKind = "cron" | "event" | "watch_pr" | "once";
export type AutomationRunStatus =
  | "pending"
  | "running"
  | "skipped_precheck"
  | "folded"
  | "succeeded"
  | "failed"
  | "circuit_broken"
  | "denied_sender"
  | "timed_out";

export interface AutomationDefinition {
  automation_id: string;
  name: string;
  kind: AutomationKind;
  enabled: boolean;
  manager_id: string;
  project_id: string | null;
  cron: string | null;
  timezone: string;
  event_source: string | null;
  event_filter: Record<string, unknown>;
  precheck_command: string | null;
  precheck_timeout_sec: number;
  precheck_work_dir: string;
  subject_key_template: string;
  once: boolean;
  deadline_at: string | null;
  fired_once_at: string | null;
  target_session_key: string | null;
  origin_dispatch_id: string | null;
  work_item_id: string | null;
  prompt_template: string;
  entity_ref: string | null;
  max_fix_attempts: number;
  fix_attempts_used: number;
  who_can_ask: string[];
  owner_gate: boolean;
  next_fire_at: string | null;
  last_fired_at: string | null;
  metadata: Record<string, unknown>;
  created_at: string | null;
  updated_at: string | null;
}

export interface AutomationRun {
  run_id: string;
  automation_id: string;
  subject_key: string;
  status: AutomationRunStatus;
  trigger_reason: string;
  folded_count: number;
  folded_events: Record<string, unknown>[];
  precheck_exit_code: number | null;
  precheck_stdout_tail: string;
  precheck_stderr_tail: string;
  llm_tokens_used: number;
  target_ref: string;
  error: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface WatchPRCompanion {
  watch_id: string;
  manager_id: string;
  entity_kind: string;
  entity_ref: string;
  state: string;
  max_attempts: number;
}

export async function listAutomations(
  params: { kind?: AutomationKind; enabled?: boolean; manager_id?: string; project_id?: string; limit?: number } = {},
  signal?: AbortSignal,
): Promise<{ automations: AutomationDefinition[] }> {
  return unwrapImmediate(await callV1<{ automations: AutomationDefinition[] }>("/api/v1/automations/list", params, { signal }));
}

export async function listAutomationRuns(
  params: { automation_id?: string; status?: AutomationRunStatus; subject_key?: string; limit?: number } = {},
  signal?: AbortSignal,
): Promise<{ runs: AutomationRun[] }> {
  return unwrapImmediate(await callV1<{ runs: AutomationRun[] }>("/api/v1/automations/runs_list", params, { signal }));
}

export async function updateAutomation(
  automation_id: string,
  fields: { enabled?: boolean; name?: string; precheck_command?: string | null; max_fix_attempts?: number },
  signal?: AbortSignal,
): Promise<{ automation: AutomationDefinition }> {
  return unwrapImmediate(
    await callV1<{ automation: AutomationDefinition }>("/api/v1/automations/update", { automation_id, ...fields }, { signal }),
  );
}

export async function triggerAutomation(
  automation_id: string,
  options: { subject_key?: string; skip_precheck?: boolean; signal?: AbortSignal } = {},
): Promise<{ run: AutomationRun; folded: boolean; skipped: boolean }> {
  const { signal, ...rest } = options;
  return unwrapImmediate(
    await callV1<{ run: AutomationRun; folded: boolean; skipped: boolean }>(
      "/api/v1/automations/trigger",
      { automation_id, ...rest },
      { signal },
    ),
  );
}

export async function watchPrAutomation(
  params: {
    entity_ref: string;
    name?: string;
    origin_dispatch_id?: string | null;
    max_fix_attempts?: number;
    who_can_ask?: string[];
    owner_gate?: boolean;
    precheck_command?: string | null;
  },
  signal?: AbortSignal,
): Promise<{ automation: AutomationDefinition; watch: WatchPRCompanion; created: boolean }> {
  return unwrapImmediate(
    await callV1<{ automation: AutomationDefinition; watch: WatchPRCompanion; created: boolean }>(
      "/api/v1/automations/watch_pr",
      params,
      { signal },
    ),
  );
}

// --- Track C: Contract Gates & Decision Ledger ---

export type MergePolicyMode = "confirm_each" | "preapproved" | "direct";
export type PreapprovalStatus = "active" | "consumed" | "exceeded" | "revoked";
export type GateDecision = "pending" | "allowed" | "needs_you" | "blocked" | "merged";
export type AutonomyLevel = "L0_suggest" | "L1_confirm" | "L2_act_notify" | "L3_silent";
export type DecisionBasisKind = "rule" | "grant" | "precedent" | "none";
export type DecisionOutcome = "pending" | "executed" | "escalated_needs_you" | "denied";

export interface RepoMergePolicy {
  repo: string;
  policy: MergePolicyMode;
  require_ci_green: boolean;
  require_review_clean: boolean;
  protected_paths: string[];
  updated_by: string;
  updated_at: string | null;
  is_default: boolean;
}

export interface MergePreapproval {
  preapproval_id: string;
  repo: string;
  work_item_id: string | null;
  branch_pattern: string;
  allowed_paths: string[];
  acceptance_criteria: string;
  max_files_changed: number;
  status: PreapprovalStatus;
  approved_by: string;
  expires_at: string | null;
  consumed_by_pkg_id: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface ChangePackage {
  package_id: string;
  repo: string;
  branch: string;
  head_sha: string;
  pr_number: number | null;
  pr_url: string | null;
  task_id: string | null;
  work_item_id: string | null;
  preapproval_id: string | null;
  changed_paths: string[];
  executed_ci_jobs_count: number;
  ci_green: boolean;
  review_clean: boolean;
  open_review_threads: number;
  behaviour_change: boolean;
  security_relevant: boolean;
  gate_decision: GateDecision;
  gate_reasons: string[];
  created_at: string | null;
  updated_at: string | null;
}

export interface DecisionLedgerEntry {
  decision_id: string;
  manager_id: string;
  session_key: string | null;
  work_item_id: string | null;
  action_class: string;
  requested_level: AutonomyLevel;
  level_applied: AutonomyLevel;
  basis_kind: DecisionBasisKind;
  basis_ref: string;
  demoted: boolean;
  demote_reason: string;
  outcome: DecisionOutcome;
  payload_summary: Record<string, unknown>;
  created_at: string | null;
}

export interface EvaluateMergeResult {
  gate_decision: GateDecision;
  gate_reasons: string[];
  allowed: boolean;
  package: ChangePackage;
  policy: RepoMergePolicy;
  preapproval: MergePreapproval | null;
  exceeded_preapproval_id: string | null;
}

export async function getRepoMergePolicy(repo: string, signal?: AbortSignal): Promise<{ policy: RepoMergePolicy }> {
  return unwrapImmediate(await callV1<{ policy: RepoMergePolicy }>("/api/v1/contract_gates/policy_get", { repo }, { signal }));
}

export function setRepoMergePolicy(
  params: {
    repo: string;
    policy: MergePolicyMode;
    require_ci_green?: boolean;
    require_review_clean?: boolean;
    protected_paths?: string[];
  },
  signal?: AbortSignal,
): Promise<{ policy: RepoMergePolicy } | V1PendingConfirmation> {
  return callV1<{ policy: RepoMergePolicy }>("/api/v1/contract_gates/policy_set", params, { signal });
}

export function confirmRepoMergePolicy(
  confirmationId: string,
  session: string,
  signal?: AbortSignal,
): Promise<{ policy: RepoMergePolicy } | V1PendingConfirmation> {
  return confirmV1<{ policy: RepoMergePolicy }>(confirmationId, session, signal);
}

export async function listMergePreapprovals(
  params: { repo?: string; status?: PreapprovalStatus; limit?: number } = {},
  signal?: AbortSignal,
): Promise<{ preapprovals: MergePreapproval[] }> {
  return unwrapImmediate(
    await callV1<{ preapprovals: MergePreapproval[] }>("/api/v1/contract_gates/preapproval_list", params, { signal }),
  );
}

export async function createMergePreapproval(
  params: {
    repo: string;
    allowed_paths: string[];
    branch_pattern?: string;
    acceptance_criteria?: string;
    max_files_changed?: number;
    ttl_hours?: number;
  },
  signal?: AbortSignal,
): Promise<{ preapproval: MergePreapproval }> {
  return unwrapImmediate(
    await callV1<{ preapproval: MergePreapproval }>("/api/v1/contract_gates/preapproval_create", params, { signal }),
  );
}

export async function revokeMergePreapproval(
  preapproval_id: string,
  signal?: AbortSignal,
): Promise<{ preapproval: MergePreapproval }> {
  return unwrapImmediate(
    await callV1<{ preapproval: MergePreapproval }>("/api/v1/contract_gates/preapproval_revoke", { preapproval_id }, { signal }),
  );
}

export async function evaluateMergeGate(
  package_id: string,
  options: { preapproval_id?: string | null; enforce?: boolean; signal?: AbortSignal } = {},
): Promise<EvaluateMergeResult> {
  const { signal, ...rest } = options;
  return unwrapImmediate(
    await callV1<EvaluateMergeResult>("/api/v1/contract_gates/evaluate_merge", { package_id, ...rest }, { signal }),
  );
}

export async function listDecisionLedger(
  params: { manager_id?: string; action_class?: string; basis_kind?: DecisionBasisKind; demoted_only?: boolean; limit?: number } = {},
  signal?: AbortSignal,
): Promise<{ decisions: DecisionLedgerEntry[] }> {
  return unwrapImmediate(
    await callV1<{ decisions: DecisionLedgerEntry[] }>("/api/v1/contract_gates/decisions_list", params, { signal }),
  );
}
