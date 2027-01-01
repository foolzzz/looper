import { randomId } from "@/lib/ids";
import { isSessionEnded, SessionEndedError } from "@/lib/session";
import { callV1, confirmV1, streamV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

export interface SystemStatus {
  status: "running";
  agents: Record<string, AgentStatus>;
  tasks: { total: number; running: number; completed: number };
  channels: { web: WebHealth };
  /** The startup self-check, as `looper doctor` prints it. */
  checks: SelfCheck[];
  /** True for a browser session (password or sign-in link), which can sign out. */
  can_sign_out: boolean;
  drain?: {
    phase: "serving" | "draining" | "drained";
    scope?: "turns" | "runs" | null;
    waiting?: {
      runs?: unknown[];
      manager_turns?: string[];
      planner_turns?: string[];
    };
  };
  turn_binding?: TurnBindingStatus;
  managers?: { id: string; name: string; running: boolean; busy: boolean; healthy: boolean;
    sync: "pending" | "ok"; sync_error?: string; turn_binding: TurnBindingStatus }[];
}

export interface AgentStatus {
  healthy: boolean;
  state: string;
  up: boolean;
  restart_count: number;
  last_crash_at: string | null;
  next_restart_at: string | null;
  agent_type: string;
}

export interface WebHealth { channel: "web"; healthy: boolean; active_sse_streams: number }

export interface TurnBindingStatus {
  enforced: boolean;
  mismatches: number;
  by: { reason: string; runtime: string; tool: string; count: number; manager?: string }[];
  matches?: { by: string; when: string; count: number }[];
}

/** One startup check; "skip" means not checked, with the reason in `detail`. */
export interface SelfCheck {
  id: string;
  label: string;
  status: "ok" | "warn" | "fail" | "skip" | "pending";
  detail: string;
  fix: string;
}

export interface ProviderLimitWindow {
  window_name: string;
  status: "allowed" | "warning" | "rejected";
  utilization: number | null;
  resets_at: string | null;
  window_minutes: number | null;
  source: string;
  record_id: number | null;
  observed_at: string;
}

export interface ProviderDailyUsage {
  day: string;
  runs: number;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_read_input_tokens: number | null;
  cache_creation_input_tokens: number | null;
  cost_usd: number | null;
  quota_failures: number | null;
}

export interface ProviderAdmissionStatus {
  state: "open" | "frozen" | "probing" | "degraded";
  until: string | null;
  until_known: boolean;
  waiting: Record<"interactive" | "user_task" | "recovery" | "background", number>;
  running: number;
  limit: number | null;
}

export interface ProviderLimits {
  enabled: boolean;
  providers: {
    provider_id: string;
    name: string;
    cost_basis: "api_equivalent" | "reported";
    windows: ProviderLimitWindow[];
    usage: ProviderDailyUsage[];
    admission?: ProviderAdmissionStatus | null;
  }[];
}

export async function fetchProviderLimits(providerId: string, signal?: AbortSignal): Promise<ProviderLimits> {
  const result = await callV1<ProviderLimits>("/api/v1/providers/limits", { provider_id: providerId }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchAdmissionSettings(signal?: AbortSignal): Promise<{ enabled: boolean }> {
  const result = await callV1<{ enabled: boolean }>("/api/v1/admission_settings/get", {}, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export function updateAdmissionSettings(enabled: boolean, confirmation?: V1PendingConfirmation) {
  return confirmation ? confirmV1<{ enabled: boolean }>(confirmation.confirmation_id, confirmation.session)
    : callV1<{ enabled: boolean }>("/api/v1/admission_settings/update", { enabled });
}

export function clearProviderLimits(providerId: string, confirmation?: V1PendingConfirmation) {
  return confirmation ? confirmV1<{ state: string }>(confirmation.confirmation_id, confirmation.session)
    : callV1<{ state: string }>("/api/v1/providers/limits_clear", { provider_id: providerId });
}

export function updateLimitSignalsSettings(enabled: boolean, confirmation?: V1PendingConfirmation) {
  return confirmation ? confirmV1<{ enabled: boolean }>(confirmation.confirmation_id, confirmation.session)
    : callV1<{ enabled: boolean }>("/api/v1/limit_signals_settings/update", { enabled });
}

export type PoolQuotaGroup = "all" | "gemini" | "3p";

export interface ProviderPoolCooldown {
  quota_group: PoolQuotaGroup;
  reason: string;
  cooldown_until: string | null;
  until_known: boolean;
  backoff_step: number;
}

export interface ProviderPoolWindow {
  window_name: string;
  quota_group: PoolQuotaGroup;
  status: "allowed" | "warning" | "rejected";
  utilization: number | null;
  resets_at: string | null;
  window_minutes: number | null;
  source: string;
  observed_at: string | null;
}

export interface ProviderPoolAccount {
  account_id: string;
  provider_id: string;
  runtime_type: "agy" | "claude-code" | "codex" | "grok";
  label: string;
  email_hint: string;
  auth_slot: "default" | "legacy" | "unified";
  status: "active" | "paused" | "signed_out";
  priority: number;
  last_used_at: string | null;
  last_quota_polled_at: string | null;
  last_error: string;
  created_at: string | null;
  cooldowns: ProviderPoolCooldown[];
  windows: ProviderPoolWindow[];
}

export const HOST_LOGIN_ACCOUNT_ID = "__host__";
export type ProviderOAuthMode = "pool" | "host";

let _cachedProviderPoolModes: Record<string, ProviderOAuthMode> = {};

export function getCachedProviderPoolModes(): Record<string, ProviderOAuthMode> {
  return { ..._cachedProviderPoolModes };
}

export async function fetchProviderPoolAccounts(providerId?: string, signal?: AbortSignal): Promise<ProviderPoolAccount[]> {
  const result = await callV1<{ accounts: ProviderPoolAccount[]; modes?: Record<string, ProviderOAuthMode> }>(
    "/api/v1/provider_pool/list",
    providerId ? { provider_id: providerId } : {},
    { signal },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  if (result.modes && typeof result.modes === "object") {
    _cachedProviderPoolModes = { ...result.modes };
  }
  return result.accounts;
}

export async function importHostPoolAccount(
  providerId: string,
  options?: { label?: string | null; priority?: number },
): Promise<{ account: ProviderPoolAccount; imported_from: string }> {
  const body: Record<string, unknown> = { provider_id: providerId };
  if (options?.label !== undefined) body.label = options.label;
  if (options?.priority !== undefined) body.priority = options.priority;
  const result = await callV1<{ account: ProviderPoolAccount; imported_from: string }>(
    "/api/v1/provider_pool/import_host",
    body,
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function importCredentialPoolAccount(
  providerId: string,
  label: string,
  credentialJson: string,
  priority = 100,
): Promise<ProviderPoolAccount> {
  const result = await callV1<{ account: ProviderPoolAccount }>("/api/v1/provider_pool/import_credential", {
    provider_id: providerId,
    label,
    priority,
    credential_json: credentialJson,
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.account;
}

export async function updatePoolAccount(
  accountId: string,
  fields: { label?: string; priority?: number; status?: "active" | "paused" },
): Promise<ProviderPoolAccount> {
  const result = await callV1<{ account: ProviderPoolAccount }>("/api/v1/provider_pool/update", {
    account_id: accountId,
    ...fields,
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.account;
}

export async function removePoolAccount(accountId: string): Promise<string> {
  const result = await callV1<{ deleted: string }>("/api/v1/provider_pool/remove", { account_id: accountId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.deleted;
}

export async function pollPoolUsage(params: { provider_id?: string; account_id?: string }): Promise<ProviderPoolAccount[]> {
  const result = await callV1<{ accounts: ProviderPoolAccount[] }>("/api/v1/provider_pool/poll_usage", params);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.accounts;
}

export async function clearPoolCooldown(accountId: string, quotaGroup?: PoolQuotaGroup): Promise<ProviderPoolAccount> {
  const body: Record<string, unknown> = { account_id: accountId };
  if (quotaGroup) body.quota_group = quotaGroup;
  const result = await callV1<{ account: ProviderPoolAccount }>("/api/v1/provider_pool/clear_cooldown", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.account;
}

export type PoolOAuthJobState = "pending" | "awaiting_auth" | "completed" | "failed";
export type PoolOAuthMode = "browser" | "code";

export interface PoolOAuthStartResult {
  job_id: string;
  provider_id: string;
  runtime_type: "agy" | "claude-code" | "codex" | "grok";
  state: PoolOAuthJobState;
  auth_url: string | null;
  device_code?: string | null;
  message: string;
  needs_code?: boolean;
}

export interface PoolOAuthPollResult {
  job_id: string;
  state: PoolOAuthJobState;
  auth_url: string | null;
  device_code?: string | null;
  account_id: string | null;
  message: string;
  error: string | null;
  needs_code?: boolean;
}

export async function startPoolOAuthLogin(
  providerId: string,
  options?: { label?: string | null; priority?: number; mode?: PoolOAuthMode },
): Promise<PoolOAuthStartResult> {
  const body: Record<string, unknown> = { provider_id: providerId };
  if (options?.label !== undefined) body.label = options.label;
  if (options?.priority !== undefined) body.priority = options.priority;
  if (options?.mode !== undefined) body.mode = options.mode;
  const result = await callV1<PoolOAuthStartResult>("/api/v1/provider_pool/oauth_start", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function pollPoolOAuthLogin(jobId: string, signal?: AbortSignal): Promise<PoolOAuthPollResult> {
  const result = await callV1<PoolOAuthPollResult>(
    "/api/v1/provider_pool/oauth_poll",
    { job_id: jobId },
    { signal },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function submitPoolOAuthCode(
  jobId: string,
  code: string,
): Promise<PoolOAuthPollResult> {
  const result = await callV1<PoolOAuthPollResult>("/api/v1/provider_pool/oauth_submit_code", {
    job_id: jobId,
    code,
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function pinSessionPoolAccount(
  sessionKey: string,
  accountId: string | null,
): Promise<{ session_key: string; account_id: string | null }> {
  const result = await callV1<{ session_key: string; account_id: string | null }>(
    "/api/v1/provider_pool/pin_session_account",
    { session_key: sessionKey, account_id: accountId },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function getSessionPoolAccount(
  sessionKey: string,
  signal?: AbortSignal,
): Promise<{ session_key: string; account_id: string | null }> {
  const result = await callV1<{ session_key: string; account_id: string | null }>(
    "/api/v1/provider_pool/get_session_account",
    { session_key: sessionKey },
    { signal },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function bindProfilePoolAccount(
  profileId: string,
  accountId: string | null,
): Promise<{ profile_id: string; account_id: string | null }> {
  const result = await callV1<{ profile_id: string; account_id: string | null }>(
    "/api/v1/provider_pool/bind_profile_account",
    { profile_id: profileId, account_id: accountId },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchProfilePoolBindings(
  signal?: AbortSignal,
): Promise<Record<string, string>> {
  const result = await callV1<{ bindings: Record<string, string> }>(
    "/api/v1/provider_pool/profile_bindings",
    {},
    { signal },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.bindings ?? {};
}

export async function fetchProviderPoolModes(
  signal?: AbortSignal,
): Promise<Record<string, ProviderOAuthMode>> {
  const result = await callV1<{ modes: Record<string, ProviderOAuthMode> }>(
    "/api/v1/provider_pool/modes",
    {},
    { signal },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  _cachedProviderPoolModes = { ...(result.modes ?? {}) };
  return result.modes ?? {};
}

export async function setProviderPoolMode(
  providerId: string,
  mode: ProviderOAuthMode,
): Promise<{ provider_id: string; mode: ProviderOAuthMode; modes: Record<string, ProviderOAuthMode> }> {
  const result = await callV1<{
    provider_id: string;
    mode: ProviderOAuthMode;
    modes: Record<string, ProviderOAuthMode>;
  }>("/api/v1/provider_pool/set_mode", {
    provider_id: providerId,
    mode,
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  if (result.modes && typeof result.modes === "object") {
    _cachedProviderPoolModes = { ...result.modes };
  }
  return result;
}

/** A ready task's status: created (from the dashboard or by the Manager) and never started. */
export const READY_STATUS = "init";
export const READY_LABEL = "Ready — not started";

export interface TaskInfo {
  task_id: string;
  requirement: string;
  /** What the task is called: its title, else its goal id, else its requirement's first line (server-side). */
  name: string;
  goal_id: string;
  status: string;
  /** The status's group, from the server's one mapping. */
  group: TaskGroup;
  phase: string;
  planner_id: string | null;
  correlation_id: string;
  created_at: string;
  updated_at?: string | null;
  completed_at: string | null;
  /** Every task belongs to exactly one project. */
  project_id: string;
  project_name: string;
  work_dir: string;
  /** What the task's Planner, Workers and Reviewers spent so far; null when it could not be read. */
  cost?: TaskCost | null;
  /** The schedule that created the task; null for any other task (and once that schedule is deleted). */
  schedule_id: string | null;
  schedule_name: string | null;
  /** The Manager the task belongs to ("manager" is the default one) and its name (null if gone). */
  manager_id?: string;
  manager_name?: string | null;
  /** Coordinator mode: "employee" (Live Worker workbench) or "planner" (legacy step DAG). */
  coordinator_mode?: "employee" | "planner" | string | null;
  continues_schedule_session: boolean;
  /** Required checks whose current evidence failed. Present only on an attention row, and only when one did. */
  failed_checks?: string[];
  /** The step database id of the first of `failed_checks`, so the row can open that card. */
  failed_check_step?: string;
}

/** The agents that work on one task; their runs make up its cost. */
export type TaskRole = "planner" | "worker" | "reviewer";

/** A task's runs, tokens and cost on one model. */
export interface TaskModelCost {
  /** The recorded model, or null when none was recorded. */
  model: string | null;
  runs: number;
  running: number;
  unpriced_runs: number;
  interrupted_runs: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  /** Complete prompt usage vs runs missing any prompt token count. */
  cache_reported_runs: number;
  cache_missing_runs: number;
  /** Cache hit numerator and denominator, summed only over complete runs. */
  cache_hit_read_tokens: number;
  cache_hit_prompt_tokens: number;
  /** Null when none of the model's runs has a cost. */
  cost_usd: number | null;
}

/** A task's cost: the sum of its runs' own costs, in total and by the role of the agent that ran. */
export interface TaskCost {
  cost_usd: number;
  /** Every run, the running ones included. */
  runs: number;
  /** Runs still going: their cost is not known yet. */
  running: number;
  /** Finished runs that ended without a cost (Claude exited first, or their model has no price). */
  unpriced_runs: number;
  /** Runs whose cost is what a subscription's usage would cost at API prices, not money spent. */
  equivalent_runs?: number;
  /** Runs Looper priced at their provider's prices. */
  provider_price_runs?: number;
  by_role: Record<TaskRole, { cost_usd: number; runs: number }> & {
    /** When supplied, already included in the task total; distinct from manager_by_model. */
    task_manager?: { cost_usd: number; runs: number };
    explorer?: { cost_usd: number; runs: number };
    consult?: { cost_usd: number; runs: number };
  };
  by_model: TaskModelCost[];
  /** The Manager's turns about the task, by model; not in cost_usd or the spend cap. */
  manager_by_model: TaskModelCost[];
}

/** The most characters a project background may have. */
export const BACKGROUND_MAX_CHARS = 10000;

/** The most characters a harness prompt may have, at any settings layer (also in `SettingLimits`). */
export const HARNESS_MAX_CHARS = 20000;

/** How a project's tasks run; null inherits today's behavior. The Agent Profile (model and effort), harness,
 * environment and the per-run cap are agent settings (`ProjectAgentSettings`). */
export interface ProjectExecution {
  /** The most one task may spend over all its runs. */
  task_budget_usd: number | null;
  /** At the task cap: fail at once (also when null) or after the Planner sums up. */
  task_budget_action: "wrap_up" | "fail" | "ask" | null;
  /** How often the Planner checks running Workers; 0 = never. */
  supervise_interval_seconds: number | null;
  /** "planner": the Planner decides which steps are reviewed; "all": every step is. */
  review_policy: "planner" | "all" | null;
  /** What a task that completes leaves in the project's knowledge: nothing ("off"), a lessons draft to confirm
   * or discard ("draft"), or a lessons document ("write"). Never null. */
  distill_lessons: "off" | "draft" | "write";
  /** Where a step that runs alongside others works: the task directory ("shared", also when null) or, in a git
   * checkout on a branch, a worktree of its own merged into the branch when the step is accepted ("worktree"). */
  step_workspaces: "shared" | "worktree" | null;
  /** The paths Looper's worktrees link back to the directory they come from (its ignored local state, such as
   * .venv or .env): a task's worktree to its workspace, a step's to its task directory; null = none. */
  workspace_links: string[] | null;
  /** Extra ignored paths copied read-only into workflow verification checkouts; null = none. */
  verification_paths: string[] | null;
  /** Where a task that names no directory of its own runs; null = in place. A new project gets "worktree". */
  task_workspaces: WorkspaceMode | null;
  /** Whether the project's agents get the operator's Claude Code notes for their directory; null = "off". */
  operator_notes: "off" | "on" | null;
  /** How many times the Planner may retry one step, 0 to 20; null = 2. */
  max_step_retries: number | null;
  /** Whether the project's Planners may define the roles their steps run as; null = "off". */
  planner_roles: "off" | "on" | null;
  /** Whether Planners may compose dependency conditions; null = "off". */
  dependency_conditions: "off" | "on" | null;
  default_workflow?: string | null;
  /** Whether a wait may run a shell command as the server's user; null = "off". */
  wait_commands: "off" | "on" | null;
  /** How long such a role's prompt and its harness may each be, 500 to 20,000 characters; null = 8,000. */
  role_text_max_chars: number | null;
  /** Whether the project's Planners may stop part of a plan at a user gate to ask the user; null = "off". Tasks a
   * schedule starts never open one. */
  user_gates: "off" | "on" | null;
  /** Hours between the reminders of a gate that waits for the user, 0 to 168; 0 = none, null = 24. */
  gate_reminder_hours: number | null;
  /** Whether the agents of the project's tasks share a room they message each other in; null = "on" (unlike the
   * other switches). */
  agent_room: "off" | "on" | null;
  /** Whether the project's agents may use the configured knowledge vault; null = "off". */
  vault: "off" | "on" | null;
  /** The room's limits (`ROOM_LIMITS` in lib/room has each one's range and default); null = the default. */
  room_post_per_minute: number | null;
  room_broadcasts_per_run: number | null;
  room_message_max_chars: number | null;
  room_messages_per_task: number | null;
  room_ping_pong_rounds: number | null;
  room_wait_max_seconds: number | null;
  /** What one consult of a seat whose run ended may spend (USD), how long it may take, how many a task may have. */
  room_consult_budget_usd: number | null;
  room_consult_timeout_seconds: number | null;
  room_consults_per_task: number | null;
  subagents?: "off" | "on" | null;
  subagent_budget_usd?: number | null;
  subagent_task_budget_usd?: number | null;
  subagents_per_run?: number | null;
  subagents_per_task?: number | null;
  advisor: "off" | "on" | null;
  advisor_consult_budget_usd: number | null;
  advisor_budget_usd: number | null;
  advisor_consults_per_task: number | null;
  advisor_consults_per_step: number | null;
  /** The Agent Profile the advisor would fall back to (not used yet); null = none. */
  advisor_fallback_profile: string | null;
  /** The project's internal domains: the request check counts them and their subdomains as a URL. */
  advisor_internal_domains: string[] | null;
}

/** A group of tasks with an optional default work directory and background. */
export type AcceptanceChecksMode = "off" | "local" | "network";
export interface AcceptanceChecksSettings { acceptance_checks: AcceptanceChecksMode }

export interface Project extends ProjectExecution {
  /** Operator-selected directory relative to the knowledge vault; unset keeps current storage. */
  knowledge_dir?: string | null;
  /** Default dispatch Manager/Bot id for tasks in this project; unset/null falls back to default secretary ("manager"). */
  default_manager_id?: string | null;
  default_manager_name?: string | null;
  /** Omitted while off; permission is changed only through acceptance_checks operations. */
  acceptance_checks?: "local" | "network";
  project_id: string;
  name: string;
  description: string;
  /** Default work directory for new tasks; "" = none. */
  work_dir: string;
  /** Added to the system prompt of the project's Planner, Workers and Reviewers; "" = none. */
  background: string;
  created_at: string;
  updated_at: string;
  task_count: number;
  /** Tasks pending, assigned, running or executing. */
  active_count: number;
  /** Its schedules; a project with any cannot be deleted. */
  schedule_count: number;
  /** Present only while agents may propose skills for the operator to confirm; absent means off. */
  skill_proposals?: "on";
  /** Omitted while off. Ended tasks propose memories instead of writing vault notes. */
  memory_closeout?: "on";
  /** Present only while the project is exempt from process confinement. */
  sandbox_exemption?: "exempt";
  sandbox_exemption_reason?: string;
}

export interface ChatSendResponse {
  correlation_id: string;
}

export interface SSEEvent {
  kind: string;
  payload: Record<string, unknown>;
}

export async function fetchStatus(signal?: AbortSignal): Promise<SystemStatus> {
  const result = await callV1<SystemStatus>("/api/v1/system/status", {}, { signal });
  if (result.status === "needs_confirmation") throw new V1Error(202, "unavailable", "Status unexpectedly needs confirmation.");
  return result;
}

/** What a task's status means at a glance; the server maps each status to one (an unknown one to "other"). */
export type TaskGroup = "needs_you" | "in_progress" | "ready" | "attention" | "completed" | "cancelled" | "other";

export const TASK_GROUPS: { id: TaskGroup; label: string }[] = [
  // A user gate of its plan waits for the user (status "waiting_user"); other steps may still run.
  { id: "needs_you", label: "Needs you" },
  // "waiting": the plan waits on time or a check, without needing the user (unlike "waiting_user").
  { id: "in_progress", label: "In progress" },
  { id: "ready", label: "Ready" },
  { id: "attention", label: "Needs attention" },
  { id: "completed", label: "Completed" },
  { id: "cancelled", label: "Cancelled" },
  { id: "other", label: "Other" },
];

export function isTaskGroup(value: string | null): value is TaskGroup {
  return TASK_GROUPS.some((g) => g.id === value);
}

/** A task whose Planner runs (also while a gate waits for the user) or is starting: it can be stopped, and must be
 * before it is deleted. */
export function isActiveTask(task: Pick<TaskInfo, "group">): boolean {
  return task.group === "needs_you" || task.group === "in_progress";
}

/** A Planner running now: one per task in progress. */
export interface LivePlanner {
  agent_id: string;
  task_id: string;
  project_id: string | null;
  project_name: string | null;
  requirement: string;
  /** What the task is called (see TaskInfo.name). */
  name: string;
}

/** A Worker or Reviewer run now, running or waiting for room under its task's limit. */
export interface LiveStepRun {
  agent_id: string;
  /** The task's current display name. */
  task_name: string;
  role: "worker" | "reviewer";
  task_id: string;
  project_id: string | null;
  project_name: string | null;
  /** The Planner's label for the step. */
  step: string;
  instruction: string;
  state: "running" | "waiting";
  /** How long it has been running, or waiting. */
  elapsed_seconds: number;
  /** The role its task's Planner defined that it runs as; absent for a built-in role's run. */
  task_role?: RunRole;
}

/** Tokens in the last 60 s; total = input + output + cache_read + cache_creation. */
export interface TokenRate {
  total: number;
  input: number;
  output: number;
  cache_read: number;
  cache_creation: number;
}

/** An agent process running now (or a Worker/Reviewer waiting for room under its task's limit). */
export interface AgentProcess {
  agent_id: string;
  role: "manager" | "planner" | "worker" | "reviewer" | "consult" | "processor";
  /** A Manager's display name; null otherwise. */
  name: string | null;
  task_id: string | null;
  task_name: string | null;
  project_id: string | null;
  project_name: string | null;
  /** A Worker's or Reviewer's step; null for others. */
  step: string | null;
  instruction: string | null;
  task_role?: RunRole;
  /** Runtime label, e.g. "Claude Code"; null while waiting. */
  runtime: string | null;
  model: string | null;
  /** OS pid when known. */
  pid: number | null;
  /** waiting: no process yet. */
  state: "running" | "waiting";
  elapsed_seconds: number;
  /** null: waiting, or the runtime reports usage only when a turn ends. */
  tpm: TokenRate | null;
}

/** How many of one role run in a project, and how many wait for their task's limit. */
export interface RoleLoad {
  running: number;
  waiting: number;
}

/** `system.overview`: what is happening now. */
/** A supervisor component that is not simply running: down and waiting to be restarted ("restarting"), or restarted
 * three times in a row without staying up 5 minutes ("crash_looping", up or down now). It is restarted for as long as
 * the server runs, each wait twice the last, from 1 s up to 5 minutes. */
export interface ComponentHealth {
  name: string;
  state: "restarting" | "crash_looping";
  /** Running now (a crash-looping one between crashes). */
  up: boolean;
  /** Restarts in a row since it last stayed up 5 minutes. */
  restart_count: number;
  last_crash_at: string | null;
  /** While it waits to start again. */
  next_restart_at: string | null;
}

export interface Overview {
  /** The installed Looper version; absent from a server that predates it. */
  version?: string;
  tasks: Record<TaskGroup, number> & { total: number; other_statuses: Record<string, number> };
  agents: {
    /** null when the server has no Manager to ask. */
    manager: { agent_id: string; state: "busy" | "idle" } | null;
    /** All fleet Managers; absent on older servers. */
    managers?: { agent_id: string; name: string; state: "busy" | "idle" | "stopped" }[];
    planners: LivePlanner[];
    workers: LiveStepRun[];
    reviewers: LiveStepRun[];
  };
  /** Agent processes running now, ordered by the server. */
  processes: AgentProcess[];
  /** All agents' tokens in the last `window_seconds`, runs that ended within it included. */
  tpm: TokenRate & { window_seconds: number };
  /** The projects with a task in progress or ready. */
  projects: {
    project_id: string;
    name: string;
    tasks: { running: number; ready: number };
    workers: RoleLoad;
    reviewers: RoleLoad;
  }[];
  idle_projects: number;
  /** The runs started since the server's local midnight. */
  spend_today: {
    since: string;
    /** Money: API-key runs at their provider's prices. */
    provider_priced_usd: number;
    /** A runtime's own login at API prices: not money spent. */
    equivalent_usd: number;
    runs: number;
    running: number;
    unpriced_runs: number;
  };
  /** The supervisor's components that are not simply running. */
  health: { unhealthy: ComponentHealth[] };
  schedules: OverviewSchedules;
}

/** One schedule as the overview lists it; each links to #projects/<project_id>/schedules/<schedule_id>. */
interface OverviewScheduleRef {
  schedule_id: string;
  name: string;
  project_id: string;
  project_name: string;
}

/** The overview's schedules: the next fires, the failing ones and today's skipped runs. */
export interface OverviewSchedules {
  total: number;
  enabled: number;
  /** Up to 5, soonest first, enabled schedules only. */
  next: (OverviewScheduleRef & { next_fire_at: string; timezone: string })[];
  /** Failures in a row, or an alert active. */
  failing: (OverviewScheduleRef & {
    timezone: string;
    consecutive_failures: number;
    failures_since: string | null;
    /** Set while the "no success for a while" alert is active: when it started. */
    stale_since: string | null;
    deadline_since: string | null;
    overlap_since: string | null;
    last_success_at: string | null;
    last_status: ScheduleRunStatus | null;
  })[];
  /** Runs since the server's local midnight. */
  skipped_today: Record<"skipped_gate" | "skipped_overlap" | "skipped_missed" | "skipped_budget" | "skipped_busy", number>;
}

export async function fetchOverview(): Promise<Overview> {
  const result = await callV1<Overview>("/api/v1/system/overview", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** A page of the Tasks list, newest first. */
export interface TasksPage {
  tasks: TaskInfo[];
  /** Pass as `before` for the next page; null at the end. */
  next_before: string | null;
  /** Counts by status filter under the other list filters (not status or cursor); each task counted once. */
  counts: Record<string, number>;
  /** With `excludeScheduled`: how many tasks (under the same filters, not status) it left out; else 0. */
  hidden_scheduled: number;
}

export type TasksPageSort = "recent" | "priority";

/** A page of tasks: `limit` (default 50, at most 200) of them older than the task `before`, filtered by project,
 * group, schedule, Manager, query and status. `statuses` is the union of several status filters. */
export async function fetchTasks(
  filters: {
    projectId?: string;
    managerId?: string;
    group?: TaskGroup;
    scheduleId?: string;
    status?: string;
    /** Two or more status filter names. The page is their union. Not together with `status`. */
    statuses?: string[];
    before?: string | null;
    limit?: number;
    query?: string;
    /** Leave out the tasks an agent schedule created (never together with `scheduleId`). */
    excludeScheduled?: boolean;
    /** Only include tasks updated/created within the last N days. */
    sinceDays?: number;
    /** Sort order: 'recent' (default) or 'priority' (anomalous -> in progress -> waiting -> completed). */
    sort?: TasksPageSort;
    /** Include archived tasks (default false). */
    includeArchived?: boolean;
  } = {},
): Promise<TasksPage> {
  const result = await callV1<TasksPage>("/api/v1/tasks/page", {
    ...(filters.projectId ? { project_id: filters.projectId } : {}),
    ...(filters.managerId ? { manager_id: filters.managerId } : {}),
    ...(filters.group ? { group: filters.group } : {}),
    ...(filters.scheduleId ? { schedule_id: filters.scheduleId } : {}),
    ...(filters.status ? { status: filters.status } : {}),
    ...(filters.statuses?.length ? { statuses: filters.statuses } : {}),
    ...(filters.before ? { before: filters.before } : {}),
    ...(filters.limit ? { limit: filters.limit } : {}),
    ...(filters.query ? { query: filters.query } : {}),
    ...(filters.excludeScheduled ? { exclude_scheduled: true } : {}),
    ...(filters.sinceDays !== undefined ? { since_days: filters.sinceDays } : {}),
    ...(filters.sort ? { sort: filters.sort } : {}),
    ...(filters.includeArchived ? { include_archived: true } : {}),
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Who a chat message goes to: the Manager, a running task's Planner, or that task's own thread. */
export type ChatTarget =
  | { kind: "manager"; id?: string }
  | { kind: "planner"; task_id: string }
  | { kind: "task"; task_id: string }
  | { kind: "live_worker"; dispatch_id: string }
  | { kind: "specialist"; specialist_id: string; project_id?: string };

/**
 * An agent on the Chat page: the global Manager, each task's Planner and the
 * Worker/Reviewer of each of its steps, finished ones included.
 */
export interface ChatTargetInfo {
  kind: "manager" | "planner" | "worker" | "reviewer";
  id: string;
  /** Only the Manager and a running task's Planner take messages. */
  can_send: boolean;
  task_id?: string;
  /** Planner: the task's requirement. */
  requirement?: string;
  /** Planner: what the task is called (see TaskInfo.name). Manager: the Manager's name. */
  name?: string;
  /** Planner: the task's status; Worker/Reviewer: its latest run's status. */
  status?: string;
  /** Worker/Reviewer: the step it ran (0-based), when known. */
  step_index?: number | null;
  instruction?: string;
  started_at?: string;
  /** Worker/Reviewer: the role its task's Planner defined that it ran as; absent for a built-in role's run. */
  task_role?: RunRole;
}

export async function fetchChatTargets(signal?: AbortSignal): Promise<ChatTargetInfo[]> {
  const result = await callV1<{ targets: ChatTargetInfo[] }>("/api/v1/operator_chat/targets", {}, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  if (!Array.isArray(result.targets)) throw new V1Error(200, "unavailable", "The server returned invalid chat targets.");
  return result.targets;
}

/** How a dashboard message to the default Manager is delivered when a reply is already running. */
export type ChatDelivery = "queue" | "steer";

export interface ChatAttachmentInput {
  filename: string;
  content_base64: string;
}

export async function sendChat(
  text: string,
  sessionId?: string,
  messageId?: string,
  target: ChatTarget = { kind: "manager" },
  options?: {
    newSessionProfileId?: string;
    delivery?: ChatDelivery;
    attachments?: ChatAttachmentInput[];
    signal?: AbortSignal;
  },
): Promise<ChatSendResponse> {
  const result = await callV1<ChatSendResponse>("/api/v1/operator_chat/send", {
    text, session_id: sessionId, message_id: messageId, target,
    ...(options?.newSessionProfileId ? { new_session_profile_id: options.newSessionProfileId } : {}),
    ...(options?.delivery ? { delivery: options.delivery } : {}),
    ...(options?.attachments?.length ? { attachments: options.attachments } : {}),
  }, { signal: options?.signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** The Manager's running turn for a chat. */
export interface ChatTurn {
  /** The envelope id. */
  message_id: string;
  /** The id the page gave its own message; null when the message did not come from this page. */
  client_message_id: string | null;
  channel: string;
  started_at: string;
  state: string;
  method: string | null;
  stopping: boolean;
  /** Whether the Manager's runtime can interrupt the reply (Claude Code, Grok); a runtime run per turn cannot. */
  can_interrupt: boolean;
  /** Whether this running turn accepts per-message steer (`delivery: "steer"`). Absent on older servers. */
  can_steer?: boolean;
}

/** Stop the Manager's reply to a message. A 409 (no turn running, or another message's turn) resolves with its
 * `state`; other errors throw with the server's reason. */
export async function stopChatReply(messageId: string): Promise<{ state: string; method: string | null }> {
  try {
    const result = await callV1<{ state: "stopping" | "already_stopping"; phase: string | null; method: string | null }>(
      "/api/v1/operator_chat/stop", { message_id: messageId });
    if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
    return { state: result.state, method: result.method };
  } catch (error) {
    if (error instanceof V1Error && error.status === 409 && error.code === "conflict" && error.details?.state) {
      return { state: error.details.state, method: null };
    }
    throw error;
  }
}

/** Who tells a direct chat or the dashboard chat that its task ended: the code notice, or the Manager. */
export type CompletionTurns = "off" | "dm_only";

/** One enabled Lark or Telegram bot whose configuration has no operator id. */
export interface MissingOperatorBot {
  channel_id: string;
  channel_type: string;
  name: string;
}

/** The chat's system settings (Settings → Chat). */
export interface ChatSettings {
  /** Whether a reply can be stopped (Esc, the Stop button, /stop). Experimental; off by default. */
  stop_enabled: boolean;
  /** Whether the Manager tells direct chats and the dashboard chat of a task's end (the effective value). */
  completion_turns: CompletionTurns;
  /** True when no value is stored: the built-in default applies (``dm_only``, scheduled runs excluded). */
  completion_turns_is_default: boolean;
  /** Whether the ledger records what waits, what was decided and who does what. Off by default. */
  ledger_enabled: boolean;
  /** Present when an update turns the ledger on: bots with no operator id. */
  missing_operator_ids?: MissingOperatorBot[];
}

export interface ChatSettingsUpdate {
  stop_enabled?: boolean | null;
  completion_turns?: CompletionTurns | null;
  ledger_enabled?: boolean | null;
}

/** A typed, non-blocking warning returned next to a successful settings save. */
export interface SettingWarning {
  reason: string;
  message: string;
  fixes: string[];
}

/** Operator-only session routing controls, independent of client chat settings. */
export interface SessionRoutingSettings {
  /** Whether the default Manager gives each group and each other sender's direct chat a session of its own. Off by default. */
  session_routing_enabled: boolean;
  /** How many sessions keep a process running (1..16, default 2). */
  max_resident: number;
  /** Present when an update turns session routing on: bots with no operator id. Empty when every bot has one. */
  missing_operator_ids?: MissingOperatorBot[];
  /** Present when an update enables a setting whose restricted sessions the current runtime cannot start. */
  warnings?: SettingWarning[];
}

export interface SessionRoutingSettingsUpdate {
  session_routing_enabled?: boolean | null;
  max_resident?: number | null;
}

export async function fetchSessionRoutingSettings(): Promise<SessionRoutingSettings> {
  const result = await callV1<SessionRoutingSettings>("/api/v1/session_routing/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateSessionRoutingSettings(body: SessionRoutingSettingsUpdate): Promise<SessionRoutingSettings> {
  const result = await callV1<SessionRoutingSettings>("/api/v1/session_routing/update", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Operator-only turn-context settings; independent of client chat controls. */
export interface TurnContextSettings {
  turn_context_enabled: boolean;
  timezone: string | null;
  server_timezone: string;
  reply_language: "zh-CN" | "en";
  missing_operator_ids?: MissingOperatorBot[];
}

export interface TurnContextSettingsUpdate {
  turn_context_enabled?: boolean | null;
  timezone?: string | null;
  reply_language?: "zh-CN" | "en" | null;
}

export async function fetchTurnContextSettings(): Promise<TurnContextSettings> {
  const result = await callV1<TurnContextSettings>("/api/v1/turn_context_settings/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateTurnContextSettings(body: TurnContextSettingsUpdate): Promise<TurnContextSettings> {
  const result = await callV1<TurnContextSettings>("/api/v1/turn_context_settings/update", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** The task ends of the last 24 hours, by how they were told (``manager_events.summary``). */
export interface CompletionSummary {
  window_hours: number;
  total: number;
  by_state: Partial<Record<"pending" | "running" | "delivered" | "fallback" | "skipped", number>>;
  by_reason: Record<string, number>;
  turn_cost_usd: number;
  pending: number;
  oldest_pending_seconds: number | null;
  /** The last completion turns all fell back to the code notice (the feature spends and does not work). */
  failing: boolean;
}

export async function fetchCompletionSummary(): Promise<CompletionSummary> {
  const result = await callV1<CompletionSummary>("/api/v1/manager_events/summary", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchChatSettings(): Promise<ChatSettings> {
  const result = await callV1<ChatSettings>("/api/v1/chat_settings/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateChatSettings(
  body: ChatSettingsUpdate,
): Promise<ChatSettings> {
  const result = await callV1<ChatSettings>("/api/v1/chat_settings/update", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Operator-only Manager observations, separate from client-visible chat settings. */
export interface ManagerMetricsSettings { enabled: boolean }

export async function fetchManagerMetricsSettings(): Promise<ManagerMetricsSettings> {
  const result = await callV1<ManagerMetricsSettings>("/api/v1/manager_metrics_settings/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateManagerMetricsSettings(body: { enabled: boolean | null }): Promise<ManagerMetricsSettings> {
  const result = await callV1<ManagerMetricsSettings>("/api/v1/manager_metrics_settings/update", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Operator-only shared outbound gateway controls; separate from chat settings. */
export interface OutboundGatewaySettings {
  outbound_enabled: boolean;
  send_qps: number;
  write_qps: number;
  edit_interval_seconds: number;
  max_in_flight: number;
}

export async function fetchOutboundGateway(): Promise<OutboundGatewaySettings> {
  const result = await callV1<OutboundGatewaySettings>("/api/v1/outbound_gateway/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateOutboundGateway(
  body: { [K in keyof OutboundGatewaySettings]?: OutboundGatewaySettings[K] | null },
): Promise<OutboundGatewaySettings> {
  const result = await callV1<OutboundGatewaySettings>("/api/v1/outbound_gateway/update", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** The default Manager's persona (Settings → Chat). Empty strings are unset. */
export interface ManagerPersona {
  name: string;
  address: string;
  tone: string;
  notes: string;
}

export async function fetchManagerPersona(): Promise<ManagerPersona> {
  const result = await callV1<ManagerPersona>("/api/v1/manager_persona/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateManagerPersona(body: ManagerPersona): Promise<ManagerPersona> {
  const result = await callV1<ManagerPersona>("/api/v1/manager_persona/update", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** The processor's system setting, and the hooks the machine's administrator set for its runtime (they run in every
 * processor run and see the messages it processes; null for none). */
export interface ProcessorSettings {
  refuse_with_managed_hooks: boolean;
  managed_hooks: { source: string; events: string[]; readable: boolean } | null;
}

export async function fetchProcessorSettings(): Promise<ProcessorSettings> {
  const result = await callV1<ProcessorSettings>("/api/v1/processor_settings/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateProcessorSettings(body: { refuse_with_managed_hooks: boolean | null }): Promise<ProcessorSettings> {
  const result = await callV1<ProcessorSettings>("/api/v1/processor_settings/update", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** The Manager's running turn that answers this web chat, or null when none is running. */
export async function fetchChatTurn(sessionId: string): Promise<ChatTurn | null> {
  const result = await callV1<{ turn: ChatTurn | null }>("/api/v1/operator_chat/turn", { session_id: sessionId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.turn;
}

/** What choosing a profile does to the Manager's session. */
export type ManagerSessionEffect = "current" | "resumes" | "new_session" | "starts";

export interface ManagerProfileChoice {
  number: number;
  profile_id: string;
  name: string;
  runtime: string;
  provider: string;
  model: string;
  effect: ManagerSessionEffect;
  problem: string | null;
}

/** The session view's effective profile: runtime, provider, model and effort as the server words them. */
export interface ManagerSessionProfileSummary {
  profile_id: string;
  name: string;
  runtime: string;
  provider: string;
  model: string;
  effort: string | null;
}

export function sessionProfileLabel(profile: ManagerSessionProfileSummary): string {
  return `${profile.name} — ${profile.runtime} · ${profile.provider} / ${profile.model}${profile.effort ? ` · ${profile.effort}` : ""}`;
}

export interface ManagerSessionView {
  session: { active: boolean; runtime: string | null; profile_id: string | null };
  selected: { profile_id: string; name: string } | null;
  effective: { profile: ManagerSessionProfileSummary | null; source: SettingSource };
  problem: string | null;
  /** What following Settings does to the saved session; null when Settings' profile cannot launch. */
  follow_settings: { name: string; effect: ManagerSessionEffect } | null;
  choices: ManagerProfileChoice[];
}

export async function fetchManagerSession(
  managerId = "manager",
  signal?: AbortSignal,
  /** An operator session's thread id; absent reads the main session, as before. */
  sessionId?: string,
): Promise<ManagerSessionView> {
  const body: Record<string, unknown> = {
    ...(managerId === "manager" ? {} : { manager: managerId }),
    ...(sessionId ? { session_id: sessionId } : {}),
  };
  const result = await callV1<ManagerSessionView>("/api/v1/manager_session/get", body, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Choose the Manager session's Agent Profile; null follows Settings. With `sessionId`, the choice is stored on that
 * operator session instead of the main session. */
export async function setManagerSessionProfile(
  profileId: string | null,
  managerId = "manager",
  sessionId?: string,
): Promise<ManagerSessionView & { effect: ManagerSessionEffect; text: string }> {
  const body: Record<string, unknown> = {
    profile_id: profileId,
    ...(managerId === "manager" ? {} : { manager: managerId }),
    ...(sessionId ? { session_id: sessionId } : {}),
  };
  const result = await callV1<ManagerSessionView & { effect: ManagerSessionEffect; text: string }>(
    "/api/v1/manager_session/select_profile", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Why a Lark or Telegram answer did not reach its chat: the channel no longer knew the chat (it restarted), or it
 * could not send the answer. */
export type DeliveryFailure = "no_chat" | "send_failed";

export interface DbChatMessage {
  message_id: string;
  role: string;
  content: string;
  /** The channel the turn came in on: "web", "telegram", "lark" or "lark_bot". */
  channel?: string;
  created_at: string;
  /** Set for a Lark or Telegram answer its channel did not deliver, with the channel's error. */
  delivery_failure?: DeliveryFailure | null;
  delivery_error?: string | null;
}

/** A conversation asked for under one Manager that belongs to another (`managerId`; the server's 409): never shown or
 * continued there. */
export class ForeignConversationError extends Error {
  readonly managerId: string;
  constructor(message: string, managerId: string) {
    super(message);
    this.name = "ForeignConversationError";
    this.managerId = managerId;
  }
}

function foreignConversation(error: unknown): ForeignConversationError | null {
  if (!(error instanceof V1Error) || error.status !== 409 || typeof error.details?.manager_id !== "string") return null;
  return new ForeignConversationError(error.message, error.details.manager_id);
}

export interface ForkSessionResult {
  session_id: string;
  manager: string;
  source_session_id: string;
  copied_count: number;
  title: string;
}

/** Fork a Manager conversation from any message into a new session with copied history (up to 200 messages). */
export async function forkOperatorSession(params: {
  session_id: string;
  manager?: string;
  up_to_message_id?: number | string | null;
  title?: string | null;
}): Promise<ForkSessionResult> {
  const body: Record<string, unknown> = { session_id: params.session_id };
  if (params.manager) body.manager = params.manager;
  if (params.up_to_message_id !== undefined && params.up_to_message_id !== null) {
    body.up_to_message_id = params.up_to_message_id;
  }
  if (params.title !== undefined && params.title !== null) body.title = params.title;
  const result = await callV1<ForkSessionResult>("/api/v1/operator_chat/fork_session", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** A session's newest messages (up to 200), oldest first. With `managerId`, a session of another Manager is a
 * `ForeignConversationError`. */
export async function fetchChatMessages(
  sessionId: string,
  signal?: AbortSignal,
  managerId?: string,
): Promise<DbChatMessage[]> {
  try {
    const result = await callV1<{ messages: DbChatMessage[] }>("/api/v1/operator_chat/messages", {
      session_id: sessionId, ...(managerId ? { manager: managerId } : {}),
    }, { signal });
    if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
    return result.messages;
  } catch (error) {
    throw foreignConversation(error) ?? error;
  }
}

/** Task-thread turn, present only on a `task-chat:` read. Other sessions omit it. */
export type TaskTurnState = "idle" | "running" | "interrupted";

/** One `operator_chat.messages` page. `before` is the server cursor, returned unchanged as `next_before`. */
export interface ChatHistoryPage {
  messages: DbChatMessage[];
  has_more: boolean;
  next_before: string | null;
  turn_state?: TaskTurnState;
}

/** A session page, oldest first. Pass `before` back exactly; this does not invent a cursor from timestamps. */
export async function fetchChatHistory(
  sessionId: string,
  options: { before?: string | null; limit?: number; signal?: AbortSignal; managerId?: string } = {},
): Promise<ChatHistoryPage> {
  try {
    const result = await callV1<ChatHistoryPage>("/api/v1/operator_chat/messages", {
      session_id: sessionId,
      ...(options.before ? { before: options.before } : {}),
      ...(options.limit ? { limit: options.limit } : {}),
      ...(options.managerId ? { manager: options.managerId } : {}),
    }, { signal: options.signal });
    if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
    const turn = result.turn_state;
    if (!Array.isArray(result.messages) || typeof result.has_more !== "boolean" || !("next_before" in result)
      || (result.next_before !== null && typeof result.next_before !== "string")
      || (turn !== undefined && turn !== "idle" && turn !== "running" && turn !== "interrupted")) {
      throw new V1Error(200, "unavailable", "服务器返回了无效的对话分页。");
    }
    return result;
  } catch (error) {
    throw foreignConversation(error) ?? error;
  }
}

/** One of the Manager's conversations on any channel, for the Chat page's conversation list (Planner threads are
 * not listed). */
export interface ChatSession {
  session_id: string;
  client: { id: string; name: string } | null;
  /** The channel the session belongs to: "web", "telegram", "lark" or "lark_bot". */
  channel: string;
  message_count: number;
  first_message_at: string;
  last_message_at: string;
  /** Who sent the last message ("user" or "assistant") and its first 200 characters. */
  last_role: string;
  last_content: string;
  /** Optional custom title override from operator_chat.update_session. */
  title?: string | null;
  /** Session archive state ("active" by default). */
  state?: "active" | "archived";
}

export async function fetchChatSessions(managerId = "manager", signal?: AbortSignal): Promise<ChatSession[]> {
  const result = await callV1<{ sessions: ChatSession[] }>("/api/v1/operator_chat/sessions",
    managerId === "manager" ? {} : { manager: managerId }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.sessions;
}

/** One conversation by its id, however long ago it was active (null when no row exists): the list holds
 * only the newest. Another Manager's is a `ForeignConversationError`. */
export async function fetchChatSession(
  sessionId: string,
  managerId = "manager",
  signal?: AbortSignal,
): Promise<ChatSession | null> {
  try {
    const result = await callV1<{ sessions: ChatSession[] }>("/api/v1/operator_chat/sessions", {
      session_id: sessionId, ...(managerId === "manager" ? {} : { manager: managerId }),
    }, { signal });
    if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
    return result.sessions[0] ?? null;
  } catch (error) {
    throw foreignConversation(error) ?? error;
  }
}

/** How long a dropped chat watch waits before it reconnects. */
const CHAT_WATCH_RETRY_MS = 3000;

/**
 * Follow an open chat for messages that answer none of its own (what the
 * Manager's Claude says on its own): each reaches `onMessage` as it is saved.
 * Reconnects while watched; the returned function stops watching.
 */
export function watchChat(
  sessionId: string,
  onMessage: (message: DbChatMessage) => void,
  managerId?: string,
): () => void {
  let stopped = false;
  let stop = () => {};
  let retry: ReturnType<typeof setTimeout> | undefined;
  const connect = () => {
    stop = streamChatThread(
      sessionId,
      (event) => {
        if (event.kind === "chat.message") onMessage(event.payload as unknown as DbChatMessage);
      },
      () => {
        if (!stopped && !isSessionEnded()) retry = setTimeout(connect, CHAT_WATCH_RETRY_MS);
      },
      managerId,
    );
  };
  connect();
  return () => {
    stopped = true;
    clearTimeout(retry);
    stop();
  };
}

export async function saveChatMessage(params: {
  session_id: string;
  message_id: string;
  role: string;
  content: string;
}): Promise<void> {
  const result = await callV1<{ ok: boolean }>("/api/v1/operator_chat/save_message", params);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  if (!result.ok) throw new V1Error(503, "unavailable", "The message could not be saved.");
}

export async function cancelTask(taskId: string): Promise<void> {
  const result = await callV1<{ task_id: string; cancelled: boolean }>("/api/v1/ops/task_control/cancel", { task_id: taskId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
}

export async function deleteTask(taskId: string): Promise<void> {
  const result = await callV1<{ deleted: string }>("/api/v1/tasks/delete", { task_id: taskId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  notifyProjectsChanged();
}

export async function stopTask(taskId: string): Promise<void> {
  const result = await callV1<{ task_id: string; stopped: boolean }>("/api/v1/ops/task_control/stop", { task_id: taskId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
}

/** Run a stopped, failed or cancelled task again: from its saved plan, or, with `startOver`, planned anew (its steps,
 * plan and Planner session are deleted). */
export async function startTask(taskId: string, { startOver = false }: { startOver?: boolean } = {}): Promise<void> {
  const action = startOver ? "start_over" : "restart";
  const result = await callV1<{ task_id: string; restarted?: boolean; started_over?: boolean; note: string }>(
    `/api/v1/ops/task_control/${action}`, { task_id: taskId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
}

/** Start a ready task; it runs at once. Fails unless the task is ready. */
export async function startReadyTask(taskId: string): Promise<void> {
  const result = await callV1<{ task_id: string; started: boolean }>("/api/v1/ops/task_control/start", { task_id: taskId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
}

/** Raise the task's own cap, or its project's per-task cap, above its spend and continue the budget-failed task. */
export async function continueTaskAtCap(taskId: string, taskBudgetUsd: number): Promise<void> {
  const result = await callV1<{ task_id: string; project_id: string; task_budget_usd: number;
    spent_usd: number; continued: string }>("/api/v1/tasks/continue", { task_id: taskId, task_budget_usd: taskBudgetUsd });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
}

/** Drop a step worktree a task that is not running keeps: its directory and branch are deleted. */
export async function discardStepWorkspace(taskId: string, workspaceId: number): Promise<StepWorkspace> {
  const result = await callV1<{ workspace: StepWorkspace }>("/api/v1/workspaces/discard",
    { task_id: taskId, workspace_id: workspaceId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.workspace;
}

export interface NewProjectFields extends Partial<ProjectExecution> {
  name: string;
  description?: string;
  /** Absolute default work directory; omit or "" for none. */
  work_dir?: string;
  /** At most BACKGROUND_MAX_CHARS characters; omit or "" for none. */
  background?: string;
  /** Default dispatch Manager/Bot id; omit or null for default secretary ("manager"). */
  default_manager_id?: string | null;
}

/** A new task names exactly one project: an existing one or one created with it. */
type TaskProjectChoice =
  | { project_id: string; project?: never }
  | { project: NewProjectFields; project_id?: never };

export async function createTask(
  params: {
    requirement: string;
    workflow?: string;
    /** The directory the task runs in (absolute or ~/...); omit to use the project's default. */
    work_dir?: string;
    config?: Record<string, unknown>;
    goal_id?: string;
    /** The Agent Profile (profile_id) of some of the task's roles, over every settings layer. */
    profile_overrides?: Partial<Record<TaskRole, string>>;
    /** Optional user-chosen advisor Agent Profile (profile_id); only valid when the project's advisor is on. */
    advisor_profile_id?: string;
    /** How it runs in its directory; omit for the default (`WorkspaceCheck.default_mode`). */
    workspace_mode?: WorkspaceMode;
    /** Where a worktree task's branch starts: a branch, tag or commit; omit for what the directory has checked out. */
    base?: string;
    /** Optional remote execution host name (--on <host>); omit for Local Mac. */
    execution_host?: string;
  } & TaskProjectChoice,
): Promise<{ task_id: string; status: string; created_at: string; project_id: string; workspace: WorkspaceCheck }> {
  const data = await callV1<{ task_id: string; status: string; created_at: string; project_id: string; workspace: WorkspaceCheck }>(
    "/api/v1/tasks/create", params,
  );
  if ("confirmation_id" in data) throw new V1Error(202, "unavailable", data.impact);
  notifyProjectsChanged();
  return data;
}

/** How a task runs in its directory: in a git worktree of it, on a branch of its own, or in the directory itself. */
export type WorkspaceMode = "worktree" | "in_place";

/** What a new task in a directory would run in, and what to know before starting it. */
export interface WorkspaceCheck {
  workspace: string;
  /** What it runs in: in_place when a worktree was asked for outside git. */
  mode: WorkspaceMode;
  requested_mode: WorkspaceMode;
  /** The mode a task gets when it does not choose one (the form's default); only from the check. */
  default_mode?: WorkspaceMode;
  /** null outside git. */
  git: { repository: string; branch: string | null; head: string; base_commit?: string } | null;
  warnings: WorkspaceWarning[];
  /** The operator's Claude Code notes for the directory. */
  notes: { found: boolean; files: string[]; omitted: string[]; error?: string };
  /** Whether the project gives its agents those notes; only from the check. */
  notes_on?: boolean;
}

export interface WorkspaceWarning {
  kind: "not_git" | "uncommitted" | "shared" | "large_checkout";
  text: string;
  files?: string[];
  tasks?: { task_id: string; name: string; status: string; mode: WorkspaceMode }[];
}

/** What a task in `dir` (else the project's directory) would run in; no `project_id` for a project about to be made. */
export async function checkWorkspace(
  params: { dir?: string; project_id?: string; mode?: WorkspaceMode; base?: string },
  signal?: AbortSignal,
): Promise<WorkspaceCheck> {
  const result = await callV1<WorkspaceCheck>("/api/v1/workspaces/check", params, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** A task's workspace as its page shows it. */
export interface TaskWorkspaceView {
  workspace_dir: string;
  mode: WorkspaceMode;
  base: string;
  /** The worktree it runs in; null for a task in place, or before its first start. */
  worktree: {
    branch: string;
    base_commit: string;
    path: string;
    repository: string;
    links: string[];
    state: "active" | "removed";
    result_commit: string | null;
    removed_at: string | null;
    /** Run in the workspace: see the task's work, merge it, drop the branch. */
    commands: UndoCommand[];
  } | null;
}

/** Move a task to another project; allowed in any task status. */
export async function setTaskProject(
  taskId: string,
  projectId: string,
): Promise<{ task_id: string; project_id: string; project_name: string }> {
  const data = await callV1<{ task_id: string; project_id: string; project_name: string }>(
    "/api/v1/tasks/move", { task_id: taskId, project_id: projectId });
  if ("status" in data) throw new V1Error(202, "unavailable", data.impact);
  notifyProjectsChanged();
  return data;
}

// --- Projects ---

/**
 * Window event fired after this dashboard creates, edits or deletes a project,
 * or creates, moves or deletes a task, so project lists and counts reload at once.
 */
/** Download the portable document from the v1 JSON envelope. */
export async function downloadConfigExport({ projects, secrets }: { projects: boolean; secrets: boolean }, signal?: AbortSignal): Promise<void> {
  const result = await callV1<{ document: Record<string, unknown> }>("/api/v1/config/export",
    { include_projects: projects, include_secrets: secrets }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  if (isSessionEnded()) throw new SessionEndedError();
  signal?.throwIfAborted();
  const url = URL.createObjectURL(new Blob([JSON.stringify(result.document)], { type: "application/json" }));
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `looper-config-${new Date().toISOString().slice(0, 10)}.json`;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

/** The largest configuration file the dashboard can import (the server's config_imports.UPLOAD_MAX_BYTES). */
export const CONFIG_IMPORT_MAX_BYTES = 256 * 1024 * 1024;

export type ConfigImportAction = "added" | "changed" | "unchanged" | "skipped";

/** What an import does or did, as `looper config import --json` prints it. */
export interface ConfigImportPlan {
  applied: boolean;
  /** Each section the file holds: how many of its entries are added, changed, unchanged and skipped. */
  counts: Record<string, Record<ConfigImportAction, number>>;
  /** Every entry but the unchanged ones: the fields that change, or why it is skipped. */
  changes: { section: string; key: string; action: Exclude<ConfigImportAction, "unchanged">; fields?: string[]; reason?: string; code?: string }[];
  /** Secrets this machine still needs; after applying, `target` is the stored row whose form takes them. */
  need_secret: { section: string; key: string; names: string[]; target?: { kind: "provider" | "mcp" | "channel"; id: string } }[];
  notes: string[];
}

/** An uploaded file waiting to be applied (or cancelled) until `expires_at`, with its preview. */
export interface ConfigImportUpload {
  import_id: string;
  bytes: number;
  expires_at: string;
  /** The file's own head: format, looper_version, exported_at and secrets ("omitted" or "included"). */
  file: Partial<Record<"format" | "looper_version" | "exported_at" | "secrets", string>>;
  plan: ConfigImportPlan;
}

/** Upload a configuration file (streamed to the server) and preview importing it; nothing is written. */
export async function uploadConfigImport(file: File): Promise<ConfigImportUpload> {
  if (isSessionEnded()) throw new SessionEndedError();
  const res = await fetch("/api/v1/config/import_upload", {
    method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: file,
  });
  if (isSessionEnded()) throw new SessionEndedError();
  const answer = await res.json();
  if (isSessionEnded()) throw new SessionEndedError();
  if (res.ok && res.status !== 202 && answer.status === "ok") return answer.result;
  throw new V1Error(res.status, answer.error?.code ?? "unavailable", answer.error?.message ?? "The upload failed.");
}

/** Apply from the dashboard's existing confirmation dialog; operator calls execute once. */
export async function applyConfigImport(importId: string): Promise<{ import_id: string; plan: ConfigImportPlan }> {
  const data = await callV1<{ import_id: string; plan: ConfigImportPlan }>(
    "/api/v1/config/import_apply", { import_id: importId });
  if ("status" in data) throw new V1Error(202, "unavailable", data.impact);
  if (!data.plan.applied) throw new V1Error(200, "unavailable", "The import was not applied.");
  notifyProjectsChanged();
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return data;
}

/** Drop an uploaded file without applying it; already gone is harmless. */
export async function cancelConfigImport(importId: string): Promise<void> {
  try {
    const data = await callV1<{ deleted: string }>("/api/v1/config/import_cancel", { import_id: importId });
    if ("status" in data) throw new V1Error(202, "unavailable", data.impact);
  } catch (err) {
    if (!(err instanceof V1Error) || err.status !== 404) throw err;
  }
}

export const PROJECTS_CHANGED_EVENT = "looper:projects-changed";

/** Sent on window when a gate was answered or changed here, so the sidebar's waiting count refreshes at once. */
export const GATES_CHANGED_EVENT = "looper:gates-changed";

function notifyProjectsChanged() {
  window.dispatchEvent(new Event(PROJECTS_CHANGED_EVENT));
}

export interface ProjectsList {
  projects: Project[];
  projects_root: string;
}

export async function fetchProjectsList(): Promise<ProjectsList> {
  const result = await callV1<ProjectsList>("/api/v1/project_admin/list", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchProjects(): Promise<Project[]> {
  return (await fetchProjectsList()).projects;
}

export async function updateAcceptanceChecks(projectId: string, mode: AcceptanceChecksMode): Promise<AcceptanceChecksSettings> {
  const result = await callV1<AcceptanceChecksSettings>("/api/v1/acceptance_checks/update",
    { project_id: projectId, acceptance_checks: mode });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  notifyProjectsChanged();
  return result;
}

export type SandboxExemptionValue = "exempt" | null;
export interface SandboxExemptionSettings {
  project_id: string;
  exemption: SandboxExemptionValue;
  reason: string | null;
}

/** Operator-only. A 202 is returned for the caller to confirm; a completed save refreshes project badges. */
export async function updateSandboxExemption(
  projectId: string, exemption: SandboxExemptionValue, reason: string | null,
): Promise<SandboxExemptionSettings | V1PendingConfirmation> {
  const result = await callV1<SandboxExemptionSettings>("/api/v1/project_sandbox/update",
    { project_id: projectId, exemption, reason });
  if (!("status" in result)) notifyProjectsChanged();
  return result;
}

export type MemoryCloseoutMode = "off" | "on";
export interface MemoryCloseoutSettings { memory_closeout: MemoryCloseoutMode }

export async function updateMemoryCloseout(projectId: string, mode: MemoryCloseoutMode): Promise<MemoryCloseoutSettings> {
  const result = await callV1<MemoryCloseoutSettings>("/api/v1/memory_closeout/update",
    { project_id: projectId, memory_closeout: mode });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  notifyProjectsChanged();
  return result;
}

export async function createProject(fields: NewProjectFields): Promise<Project> {
  const result = await callV1<{ project: Project }>("/api/v1/project_admin/create", fields);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  notifyProjectsChanged();
  return result.project;
}

/** The project fields an update can change; an execution setting set to null inherits again. */
export type ProjectUpdate = Partial<Omit<NewProjectFields, "name">> & { name?: string } & {
  knowledge_dir?: string | null;
  default_manager_id?: string | null;
} & {
  [K in keyof ProjectExecution]?: ProjectExecution[K] | string;
};

/** Send only the fields to change; `work_dir: ""` and `background: ""` clear them. */
export async function updateProject(projectId: string, fields: ProjectUpdate): Promise<Project> {
  const result = await callV1<{ project: Project }>("/api/v1/project_admin/update", { project_id: projectId, fields });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  notifyProjectsChanged();
  return result.project;
}

export interface ProjectMoveFields {
  to?: string;
  link_old: boolean;
}

export interface ProjectMovePreview {
  old_dir: string;
  new_dir: string;
  impact: string;
  move_version: string;
}

export interface ProjectMoveResult {
  project: Project;
  old_dir: string;
  new_dir: string;
  link_old: boolean;
  repairs: { repository: string; ok: boolean; output: string }[];
  notes: { moved: true; from: string; to: string } | { moved: false; reason: string };
}

export async function previewProjectMove(projectId: string, fields: ProjectMoveFields): Promise<ProjectMovePreview> {
  const result = await callV1<ProjectMovePreview>("/api/v1/project_admin/preview_move_dir", { project: projectId, ...fields });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function moveProjectDirectory(projectId: string, fields: ProjectMoveFields, moveVersion: string): Promise<ProjectMoveResult> {
  const result = await callV1<ProjectMoveResult>("/api/v1/project_admin/move_dir", {
    project: projectId, ...fields, move_version: moveVersion,
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  notifyProjectsChanged();
  return result;
}

export async function previewProjectDelete(projectId: string): Promise<{ impact: string }> {
  const result = await callV1<{ impact: string }>("/api/v1/project_admin/preview_delete", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Delete after UI confirmation; if the server requires confirmation too, keep its original session. */
export async function deleteProject(projectId: string, confirmation?: V1PendingConfirmation): Promise<void | V1PendingConfirmation> {
  const result = confirmation
    ? await confirmV1<{ deleted: string }>(confirmation.confirmation_id, confirmation.session)
    : await callV1<{ deleted: string }>("/api/v1/project_admin/delete", { project_id: projectId });
  if ("status" in result) return result;
  notifyProjectsChanged();
}

// --- A project's schedules: a full task of the project on a time rule ---

/** "skip": a firing while the previous run's task is in progress is skipped; "queue": it waits (at most one). */
/** While a run is in progress: skip the firing, queue one, or start runs beside it (reentrant). */
export type ScheduleOverlap = "skip" | "queue" | "parallel";
/** After downtime: "once" runs once for all missed fires; "skip" skips them unless the latest was within 2 minutes. */
export type ScheduleCatchUp = "once" | "skip";
export type ScheduleKind = "agent" | "command" | "subscription";
export type ScheduleRunTrigger = "scheduled" | "catch_up" | "manual";
/** Final: all but "queued", "gating" and "running". Failures: "failed", "timed_out", "gate_failed" and "interrupted". */
export type ScheduleRunStatus =
  | "queued"
  | "gating"
  | "running"
  | "completed"
  | "succeeded"
  | "interrupted"
  | "failed"
  | "stopped"
  | "cancelled"
  | "timed_out"
  | "skipped_overlap"
  | "skipped_missed"
  | "skipped_gate"
  | "gate_failed"
  | "skipped_budget"
  | "skipped_busy";
export type ScheduleNotifyFormat = "report" | "deliverable";
/** "failures": failed runs and the two alerts with their recoveries; "alerts": the alerts and their recoveries
 * only; "always": every run that ran a task, and the alerts; "never": nothing is sent. */
export type ScheduleNotify = "failures" | "alerts" | "always" | "never";
export type ScheduleUserGates = "off" | "on";

/** A chat of a channel the notifications go to. */
export interface ScheduleNotifyTarget {
  channel: string;
  chat: string;
}

/** A chat a channel's sender allowlist (Settings → Channels) allows, as a schedule's notify target. */
export interface ScheduleNotifyTargetOption extends ScheduleNotifyTarget {
  label: string;
  channel_enabled: boolean;
}

/** What a subscription reads (the events of a message source after its cursor) and how its output is made. */
export interface SubscriptionInfo {
  source_id: string;
  chat_kinds: SubscriptionChatKind[];
  include_chats: string[];
  exclude_chats: string[];
  sender_kinds: SubscriptionSenderKind[];
  exclude_mentions_me: boolean;
  include_history: boolean;
  max_age_minutes: number;
  max_events: number;
  text_max_chars: number;
  quiet_word: string;
  output_header: string;
  /** What a run writes. Absent on older answers: a push. */
  output_kind?: "push" | "leads" | "intents" | "triage";
  render?: "lines_v1" | "lines_v2";
  /** Selection rules (set through the API); empty: the filter above. */
  rules?: { name: string; label: string; never_quiet: boolean }[];
  /** Where its next run starts reading. */
  cursor_seq: number;
  cursor_at: string | null;
  /** When the operator last confirmed the push target; null: output stays on the dashboard. */
  target_confirmed_at: string | null;
  /** What the operator is shown to confirm the push target (only in a single schedule's answer). */
  confirmation?: string | null;
  /** What a confirmation must name: the target, rule, zone, source and processor Profile as they are now. */
  config_version?: string;
  /** Messages of the last 7 days whose sending was cut off: they may not have been sent, and are not sent again. */
  uncertain_deliveries?: number;
}
export type SubscriptionChatKind = "p2p" | "group" | "topic" | "unknown";
export type SubscriptionSenderKind = "user" | "app";
/** The fields of a subscription a request sets; an update names the ones it changes. */
export type SubscriptionFields = Partial<Pick<SubscriptionInfo, "source_id" | "chat_kinds" | "include_chats" |
  "exclude_chats" | "sender_kinds" | "exclude_mentions_me" | "include_history" | "max_age_minutes" | "max_events" |
  "text_max_chars" | "quiet_word" | "output_header" | "output_kind">>;
/** What one subscription run read and made. */
export interface SubscriptionRunInfo {
  from_seq: number;
  to_seq: number;
  events_in_window: number;
  events_selected: number;
  events_too_old: number;
  events_over_cap: number;
  record_id: number | null;
  /** "delivered" (pushed), "quiet", "dashboard_only" (the target is not confirmed), "failed", "output_invalid",
   * "extracted" (leads or intents), "skipped" (the window was not used: `skip_reason`). */
  outcome: "pending" | "delivering" | "delivered" | "uncertain" | "quiet" | "dashboard_only" | "output_invalid" | "failed"
    | "extracted" | "skipped";
  output_text: string | null;
  notification_id: string | null;
  /** Why a skipped run did not use its window: a prompt hook blocked it, or its reply could not be read twice. */
  skip_reason?: "blocked_by_hook" | "invalid_reply" | null;
  /** Each message of its push: pending, sending, sent, failed or uncertain. */
  deliveries?: { segment: number; state: string; attempts: number; error: string | null }[];
  /** Present on a triage run: category counts for that window. Absent on push, leads and intents runs. */
  extract_counts?: {
    important: number;
    digest: number;
    ignore: number;
    uncited: number;
    raised: number;
    none?: boolean;
    dropped?: Record<string, number>;
  } | null;
}

/** One firing of a schedule (or a "Run now"), and the task it started. */
export interface ScheduleRunInfo {
  subscription?: SubscriptionRunInfo;
  run_id: string;
  schedule_id: string;
  manager_id: string;
  /** The fire time this run is for. */
  scheduled_for: string;
  /** Null while queued. */
  fired_at: string | null;
  trigger: ScheduleRunTrigger;
  /** Fires missed before this run (a catch-up run stands in for them). */
  missed: number;
  status: ScheduleRunStatus;
  /** Null for a skipped run, and while queued. */
  task_id: string | null;
  task_status: string | null;
  /** The task's title, when it has one. */
  task_title: string | null;
  /** The task's result or error, set when the run ends. */
  summary: string | null;
  /** The task's cost, live while it runs. */
  cost_usd: number | null;
  /** Why the run failed or was skipped; for "gate_failed", the reason and the tail of the gate's stderr. */
  error: string | null;
  started_at: string | null;
  finished_at: string | null;
  exit_code: number | null;
  exit_signal: number | null;
  duration_seconds: number | null;
  log: (({ file: string; path?: string } | { path: string; file?: string }) & {
    bytes: number | null; truncated: boolean;
  }) | null;
  log_tail: string | null;
  /** What the gate command printed (stored truncated); null without a gate. */
  gate_output: string | null;
  /** The run whose unfinished input this run was given. */
  carried_from: string | null;
  /** How many firings it stands for: a skip that repeated is one run, from scheduled_for to finished_at. */
  firings: number;
}

export interface ScheduleInfo {
  /** Only the answer of a save that moved the processor to another provider. */
  notices?: ProviderNotice[];
  kind: ScheduleKind;
  /** A subscription schedule's stream. */
  subscription?: SubscriptionInfo;
  command: string | null;
  env: Record<string, string>;
  env_file: string | null;
  success_deadline: string | null;
  /** HH:MM-HH:MM in the schedule's timezone: firings outside it do not happen; null: all day. */
  active_hours?: string | null;
  /** A firing is skipped (skipped_busy) while the schedule's Manager answers a message. */
  idle_only?: boolean;
  alert_policy: {
    failures_after: { value: number; default: boolean };
    stale_after_seconds: { value: number | null; default: boolean };
    overlap_after: { value: number; default: boolean };
  };
  planner_session: {
    active: boolean;
    runtime: string | null;
    profile: string | null;
    last_task_id: string | null;
    last_task_title: string | null;
    /** When the stored session began, in contrast to schedule edits. */
    updated_at: string | null;
  };
  schedule_id: string;
  project_id: string;
  project_name: string;
  manager_id: string;
  manager_name: string | null;
  template_key: string | null;
  template_inputs: Record<string, string>;
  template_name: string | null;
  name: string;
  /** Five-field cron rule, read in `timezone`. */
  cron: string;
  timezone: string;
  /** The rule in words, e.g. "Weekdays at 09:00 (America/Los_Angeles)". */
  description: string;
  requirement: string;
  /** "" = the project's default directory at firing time. */
  work_dir: string;
  overlap: ScheduleOverlap;
  /** With overlap "parallel": how many runs may be in progress at once. */
  max_parallel_runs: number;
  catch_up: ScheduleCatchUp;
  /** "default": follows the system default (Settings → Scheduler); null: no limit. */
  run_timeout_seconds: number | "default" | null;
  /** What a run that starts now gets (null: no limit). */
  run_timeout_effective_seconds: number | null;
  /** Null: the project's task spend cap applies. */
  run_budget_usd: number | null;
  /** The Agent Profile of some of a run's roles; {} = none. */
  profile_overrides: Partial<Record<TaskRole, string>>;
  /** The Worker and Reviewer limits each run's task gets as its own. */
  task_limits: ScheduleTaskLimits;
  /** A new schedule starts disabled. */
  enabled: boolean;
  /** Null while disabled. */
  next_fire_at: string | null;
  /** Set while a firing waits for a usage window. The instant is the stored reset or cooldown, not a locale clock. */
  usage_hold?: { until: string; reason: string; reset_known: boolean; window: string | null };
  last_fired_at: string | null;
  last_success_at: string | null;
  consecutive_failures: number;
  created_via: "dashboard" | "manager";
  created_at: string;
  updated_at: string;
  /** The newest run of any status. */
  last_run: ScheduleRunInfo | null;
  /** Runs in the work directory before each run; null: no gate. */
  gate_command: string | null;
  /** Null: `limits.gate_timeout_default_seconds`. */
  gate_timeout_seconds: number | null;
  /** Null: no daily cap. */
  daily_budget_usd: number | null;
  /** Separate equivalent-spend cap; effective only with cost_guard.mode = enforce. */
  daily_budget_equivalent_usd?: number | null;
  notify: ScheduleNotify;
  notify_format: ScheduleNotifyFormat;
  /** Whether this schedule's tasks may open user gates (also requires the project's permission). */
  user_gates: ScheduleUserGates;
  /** Null: dashboard only. */
  notify_target: ScheduleNotifyTarget | null;
  notify_target_available?: boolean;
  /** This schedule's runs since the server's local midnight (running ones at their cost so far). */
  spent_today_usd: number;
  /** When each alert became active; null while it is not. */
  alerts: { failures_since: string | null; stale_since: string | null; deadline_since: string | null; overlap_since: string | null };
}

/** How many Workers and Reviewers run at once in each task a schedule creates; null = the default (Settings → Roles). */
export type ScheduleTaskLimits = Record<TaskLimitRole, number | null>;

export interface ScheduleLimits {
  run_timeout_max_seconds: number;
  name_max_chars: number;
  requirement_max_chars: number;
  /** Fires closer than this make a rule invalid. */
  min_interval_seconds: number;
  /** The same for a schedule with a gate command. */
  min_interval_gated_seconds: number;
  default_timezone: string;
  /** The system default run timeout, for a schedule that follows it. */
  run_timeout_default_seconds: number | null;
  roles: TaskRole[];
  gate_command_max_chars: number;
  gate_timeout_default_seconds: number;
  gate_timeout_max_seconds: number;
  /** The most runs of a parallel schedule in progress at once. */
  max_parallel_runs_limit: number;
  /** The most a task limit (`task_limits`) may be. */
  concurrency_max: number;
  /** Empty: no channel has a sender to send to. */
  notify_targets: ScheduleNotifyTargetOption[];
}

/** A rule checked by the server: its description and next fire times, or why it is invalid. */
export interface SchedulePreview {
  min_interval_seconds: number;
  valid: boolean;
  cron: string;
  timezone: string;
  description: string | null;
  next: string[];
  error: string | null;
}

/** A new schedule's fields; one is always created disabled. */
export interface ScheduleFields {
  command?: string | null;
  env?: Record<string, string> | null;
  env_file?: string | null;
  success_deadline?: string | null;
  alert_failures_after?: number | null;
  alert_stale_after_seconds?: number | null;
  alert_overlap_after?: number | null;
  template_key?: string | null;
  template_inputs?: Record<string, string>;
  name: string;
  cron: string;
  requirement?: string;
  timezone?: string;
  work_dir?: string;
  overlap?: ScheduleOverlap;
  max_parallel_runs?: number;
  catch_up?: ScheduleCatchUp;
  /** "default": the system default (a new schedule's); null: no limit. */
  run_timeout_seconds?: number | "default" | null;
  run_budget_usd?: number | null;
  profile_overrides?: Partial<Record<TaskRole, string>>;
  /** Replaces the schedule's limits, a role left out being null; null clears both. */
  task_limits?: Partial<ScheduleTaskLimits> | null;
  /** "" or null clears it. */
  gate_command?: string | null;
  gate_timeout_seconds?: number | null;
  daily_budget_usd?: number | null;
  /** Only enforce splits the two currencies; off/observe keep the legacy mixed check. */
  daily_budget_equivalent_usd?: number | null;
  notify?: ScheduleNotify;
  notify_format?: ScheduleNotifyFormat;
  user_gates?: ScheduleUserGates;
  notify_target?: ScheduleNotifyTarget | null;
}

/** Ownership defaults to the default Manager when omitted. */
export type ScheduleCreate = ScheduleFields & { kind?: ScheduleKind; manager_id?: string; subscription?: SubscriptionFields };
/** Any mutable schedule field, plus owner and turning it on or off. */
export type ScheduleUpdate = Partial<ScheduleFields> & { enabled?: boolean; manager_id?: string; subscription?: SubscriptionFields };

/** One of the scheduler's system settings and where its value comes from. */
export interface SchedulerSetting {
  /** Null: no limit (the run timeout's built-in). */
  value: number | null;
  /** "setting" (saved in Settings) or "built-in". */
  source: "setting" | "built-in";
  built_in: number | null;
  minimum: number;
  maximum?: number;
}

export interface SchedulerSettings {
  min_interval_seconds: SchedulerSetting & { gated_value: number };
  run_timeout_seconds: SchedulerSetting;
  run_retention_days: SchedulerSetting;
}

/** Null goes back to the built-in value. */
export type SchedulerSettingsUpdate = Partial<Record<keyof SchedulerSettings, number | null>>;

export async function fetchSchedulerSettings(): Promise<SchedulerSettings> {
  const result = await callV1<SchedulerSettings>("/api/v1/scheduler_settings/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateSchedulerSettings(body: SchedulerSettingsUpdate): Promise<SchedulerSettings> {
  const result = await callV1<SchedulerSettings>("/api/v1/scheduler_settings/update", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Every project's schedules, the disabled ones too, by project name and then name (the Schedules page). */
export async function fetchAllSchedules(): Promise<ScheduleInfo[]> {
  const result = await callV1<{ schedules: ScheduleInfo[] }>("/api/v1/schedule_admin/list", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.schedules;
}

/** A project's schedules, ordered by name, and the limits their fields have. */
export async function fetchSchedules(projectId: string): Promise<{ schedules: ScheduleInfo[]; limits: ScheduleLimits }> {
  const result = await callV1<{ schedules: ScheduleInfo[]; limits: ScheduleLimits }>(
    "/api/v1/schedule_admin/project_list", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Create a schedule, disabled; 409 when the project has one with that name already. */
export async function createSchedule(projectId: string, fields: ScheduleCreate): Promise<ScheduleInfo> {
  const data = await callV1<{ schedule: ScheduleInfo }>(
    "/api/v1/schedule_admin/create", { project_id: projectId, fields });
  if ("status" in data) throw new V1Error(202, "unavailable", data.impact);
  notifyProjectsChanged();
  return data.schedule;
}

export async function fetchSchedule(scheduleId: string): Promise<ScheduleInfo> {
  const result = await callV1<{ schedule: ScheduleInfo }>("/api/v1/schedule_admin/get", { schedule_id: scheduleId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.schedule;
}

/** Send only the fields to change; enabling sets the next fire time from now, disabling clears it. */
export async function updateSchedule(scheduleId: string, fields: ScheduleUpdate): Promise<ScheduleInfo> {
  const result = await callV1<{ schedule: ScheduleInfo; notices?: ProviderNotice[] }>(
    "/api/v1/schedule_admin/update", { schedule_id: scheduleId, fields });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.notices ? { ...result.schedule, notices: result.notices } : result.schedule;
}

/** The operator's word on a subscription's push target as it is now (they were shown `subscription.confirmation`). */
export async function confirmSubscriptionTarget(scheduleId: string, configVersion: string): Promise<ScheduleInfo> {
  const result = await callV1<{ schedule: ScheduleInfo }>("/api/v1/schedule_admin/confirm_target",
    { schedule_id: scheduleId, config_version: configVersion });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.schedule;
}

/** Move a subscription's cursor to just before the first event its source ingested after `after` (an ISO time with its offset). */
export async function resetSubscriptionCursor(scheduleId: string, after: string):
    Promise<{ schedule: ScheduleInfo; cursor: { cursor_seq: number; committed_seq: number; events_after: number } }> {
  const result = await callV1<{ schedule: ScheduleInfo; cursor: { cursor_seq: number; committed_seq: number; events_after: number } }>(
    "/api/v1/schedule_admin/reset_cursor", { schedule_id: scheduleId, after });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Delete a schedule with its runs; the tasks it created stay. */
export async function deleteSchedule(scheduleId: string): Promise<void> {
  const result = await callV1<{ deleted: string }>("/api/v1/schedule_admin/delete", { schedule_id: scheduleId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  notifyProjectsChanged();
}

/** Clear the stored Planner session. A run in progress keeps its own session without writing it back. */
export async function resetSchedulePlannerSession(scheduleId: string): Promise<{ cleared: boolean }> {
  const result = await callV1<{ cleared: boolean }>(
    "/api/v1/schedule_admin/reset_planner_session", { schedule_id: scheduleId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Run now, also while disabled: the run is running, queued, skipped_overlap, or failed with its error. */
export async function runSchedule(scheduleId: string): Promise<ScheduleRunInfo> {
  const result = await callV1<{ run: ScheduleRunInfo }>("/api/v1/schedule_admin/run", { schedule_id: scheduleId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.run;
}

/** A schedule's runs, newest first. */
/** Runs that only say there was nothing to do: the gate found nothing new, or the previous run was still going. */
export type RoutineSkip = "skipped_gate" | "skipped_overlap";

export interface RunStats {
  runs: number;
  succeeded: number;
  failed: number;
  success_rate: number | null;
  avg_seconds: number | null;
  max_seconds: number | null;
}

/** A page of a schedule's runs, newest first. */
export interface ScheduleRunsPage {
  runs: ScheduleRunInfo[];
  /** Pass as `before` for the next page; null at the end. */
  next_before: string | null;
  /** How many routine skips the schedule has had in all, shown or not. */
  routine_skips: Record<RoutineSkip, number>;
  stats: { day: RunStats; week: RunStats };
}

/** A page of a schedule's runs: `limit` (default 50, at most 200), older than the run `before`, and without the
 * routine skips when `skips` is "hide". */
export async function fetchScheduleRuns(
  scheduleId: string,
  options: { limit?: number; before?: string | null; skips?: "show" | "hide"; status?: ScheduleRunStatus } = {},
): Promise<ScheduleRunsPage> {
  const result = await callV1<ScheduleRunsPage>("/api/v1/schedule_admin/runs", { schedule_id: scheduleId, ...options });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface RunLog {
  size: number;
  offset: number;
  next_offset: number | null;
  data_base64: string;
  complete: boolean;
  truncated: boolean;
}

/** Read raw log bytes, either from a byte offset or from the last lines. */
export async function fetchRunLog(
  runId: string,
  options: { offset?: number; limit_bytes?: number; tail_lines?: number } = {},
): Promise<RunLog> {
  const result = await callV1<RunLog>("/api/v1/schedule_admin/run_log", { run_id: runId, ...options });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Walk backwards in bounded byte windows; decode only after joining split UTF-8 sequences. */
export async function fetchRunLogTail(runId: string): Promise<RunLog & { text: string; partialLines: number | null }> {
  const window = 4 * 1024 * 1024;
  const log = await fetchRunLog(runId, { tail_lines: 200, limit_bytes: window });
  const bytes = (page: RunLog) => Uint8Array.from(atob(page.data_base64), (c) => c.charCodeAt(0));
  let data = bytes(log);
  let start = log.offset;
  const wanted = data.at(-1) === 10 ? 201 : 200;
  let exact = start === 0 || start > Math.max(0, log.size - window);
  for (let windows = 1; !exact && windows < 4; windows++) {
    const begin = Math.max(0, start - window);
    const preceding = bytes(await fetchRunLog(runId, { offset: begin, limit_bytes: start - begin }));
    const joined = new Uint8Array(preceding.length + data.length);
    joined.set(preceding); joined.set(data, preceding.length);
    data = joined;
    start = begin;
    exact = start === 0 || data.reduce((count, byte) => count + Number(byte === 10), 0) >= wanted;
  }
  // An untouched tail may already start at an exact line boundary (the server trims it).
  if (start > 0 && !exact) data = data.subarray(data.indexOf(10) < 0 ? data.length : data.indexOf(10) + 1);
  let count = 0;
  for (let i = data.length - 1; i >= 0; i--) {
    if (data[i] === 10 && ++count === wanted) { data = data.subarray(i + 1); break; }
  }
  const partialLines = exact ? null : data.reduce((count, byte) => count + Number(byte === 10), 0)
    + Number(data.length > 0 && data.at(-1) !== 10);
  return { ...log, text: new TextDecoder().decode(data), partialLines };
}

/** Keep bytes intact across page boundaries, including non-UTF-8 output. */
export async function downloadRunLog(
  runId: string,
  onProgress?: (downloaded: number, total: number) => void,
): Promise<Blob> {
  const parts: Uint8Array<ArrayBuffer>[] = [];
  let offset = 0;
  let downloaded = 0;
  do {
    const page = await fetchRunLog(runId, { offset, limit_bytes: 4 * 1024 * 1024 });
    const bytes = Uint8Array.from(atob(page.data_base64), (c) => c.charCodeAt(0));
    parts.push(bytes);
    downloaded += bytes.length;
    onProgress?.(downloaded, page.size);
    if (page.next_offset === null) break;
    offset = page.next_offset;
  } while (true);
  return new Blob(parts, { type: "text/plain" });
}

/** A message about a schedule: a run's result, or an alert or its recovery. */
export interface ScheduleNotification {
  notification_id: string;
  kind: "run" | "failures_alert" | "failures_recovered" | "stale_alert" | "stale_recovered";
  run_id: string | null;
  channel: string | null;
  chat: string | null;
  text: string;
  /** "dashboard": it had no target. */
  status: "sent" | "failed" | "dashboard";
  error: string | null;
  created_at: string;
}

/** A schedule's notifications, newest first. */
export async function fetchScheduleNotifications(scheduleId: string, limit?: number): Promise<ScheduleNotification[]> {
  const result = await callV1<{ notifications: ScheduleNotification[] }>(
    "/api/v1/schedule_admin/notifications", { schedule_id: scheduleId, ...(limit === undefined ? {} : { limit }) });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.notifications;
}

/** Check a rule: its description and next `count` fire times (5 by default), or why it is invalid. */
export async function previewSchedule(
  fields: { cron: string; timezone?: string; count?: number; gated?: boolean },
): Promise<SchedulePreview> {
  const result = await callV1<SchedulePreview>("/api/v1/schedule_admin/preview", fields);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

// --- A project's knowledge: documents its Planner, Workers and Reviewers read on demand ---

/** Written here (text), an uploaded text file (upload), or a file in the project's default directory (path). */
export type KnowledgeSourceKind = "text" | "upload" | "path";

export interface KnowledgeDocument {
  document_id: string;
  title: string;
  /** One line; the agents' index shows it beside the title. */
  summary: string;
  source_kind: KnowledgeSourceKind;
  /** The materialized file's name (text and upload); null for a path document. */
  filename: string | null;
  /** A path document's path, relative to the project's default directory; null otherwise. */
  path: string | null;
  /** Where agents read it. */
  read_path: string;
  /** A path document whose file is gone (agents see it listed as missing). */
  missing: boolean;
  size_bytes: number;
  sha256: string;
  created_at: string;
  updated_at: string;
}

export interface ProjectKnowledge {
  project_id: string;
  documents: KnowledgeDocument[];
  count: number;
  /** The text and upload documents' content; path documents are read live and not stored. */
  stored_bytes: number;
  /** The index agents get in their system prompt. */
  index: string;
  index_chars: number;
  caps: {
    document_max_bytes: number;
    project_max_documents: number;
    project_max_bytes: number;
    index_max_chars: number;
  };
}

export type NewKnowledgeDocument = { title: string; summary: string } & (
  | { source_kind: "text"; content: string }
  | { source_kind: "upload"; filename: string; content_base64: string }
  | { source_kind: "path"; path: string }
);

export async function fetchKnowledge(projectId: string): Promise<ProjectKnowledge> {
  const result = await callV1<ProjectKnowledge>("/api/v1/project_knowledge/list", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result;
}

/** Add a document; the server refuses one over a cap with the reason (400). */
export async function addKnowledgeDocument(projectId: string, document: NewKnowledgeDocument): Promise<ProjectKnowledge> {
  const result = await callV1<ProjectKnowledge>("/api/v1/project_knowledge/add", { project_id: projectId, document });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result;
}

/** One document and its body: stored for text and upload, the file as it is now for a path document. */
export interface KnowledgeDocumentBody {
  document: KnowledgeDocument;
  /** null when a path document's file is missing or not text; content_error says why. */
  content: string | null;
  content_error?: string;
}

export async function fetchKnowledgeDocument(projectId: string, documentId: string): Promise<KnowledgeDocumentBody> {
  const result = await callV1<KnowledgeDocumentBody>("/api/v1/project_knowledge/get", { project_id: projectId, document_id: documentId });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result;
}

/** A document's changes: title, summary and its source's fields (its kind stays). */
export type KnowledgeDocumentUpdate = {
  source_kind?: KnowledgeSourceKind;
  title?: string;
  summary?: string;
  content?: string;
  filename?: string;
  content_base64?: string;
  path?: string;
};

/** Change a document; the server refuses one over a cap with the reason (400). */
export async function updateKnowledgeDocument(
  projectId: string,
  documentId: string,
  fields: KnowledgeDocumentUpdate,
): Promise<ProjectKnowledge> {
  const result = await callV1<ProjectKnowledge>("/api/v1/project_knowledge/update", { project_id: projectId, document_id: documentId, fields });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result;
}

export async function deleteKnowledgeDocument(projectId: string, documentId: string): Promise<ProjectKnowledge> {
  const result = await callV1<ProjectKnowledge>("/api/v1/project_knowledge/delete", { project_id: projectId, document_id: documentId });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result;
}

/** A text document waiting for the user: the lessons a task's Planner wrote ("draft" mode). Agents do not see it. */
export interface KnowledgeDraft {
  draft_id: string;
  /** The task that wrote it; null once that task is deleted. */
  task_id: string | null;
  title: string;
  summary: string;
  content: string;
  size_bytes: number;
  created_at: string;
}

export interface KnowledgeDrafts {
  project_id: string;
  drafts: KnowledgeDraft[];
  count: number;
}

export async function fetchKnowledgeDrafts(projectId: string): Promise<KnowledgeDrafts> {
  const result = await callV1<KnowledgeDrafts>("/api/v1/project_knowledge/drafts", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result;
}

/** Make a draft a text document, with any changed title, summary or content; answers with the knowledge. */
export async function confirmKnowledgeDraft(
  projectId: string,
  draftId: string,
  fields: { title?: string; summary?: string; content?: string } = {},
): Promise<ProjectKnowledge> {
  const result = await callV1<ProjectKnowledge>("/api/v1/project_knowledge/confirm_draft", { project_id: projectId, draft_id: draftId, fields });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result;
}

/** Remove a draft; answers with the remaining drafts. */
export async function discardKnowledgeDraft(projectId: string, draftId: string): Promise<KnowledgeDrafts> {
  const result = await callV1<KnowledgeDrafts>("/api/v1/project_knowledge/discard_draft", { project_id: projectId, draft_id: draftId });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result;
}

// --- A project's own skills: catalog items the project writes, installed in it for its task roles ---

export interface ProjectSkill {
  /** The catalog item's id. */
  skill_id: string;
  /** A lowercase slug; the skill's directory and frontmatter name. */
  name: string;
  /** How agents see it: `project:<name>`. */
  qualified_name: string;
  /** One line; Claude Code shows it to the model to decide when to use the skill. */
  description: string;
  /** The size of its SKILL.md (frontmatter included). */
  size_bytes: number;
  created_at: string;
  updated_at: string;
  /** active: new runs load it. deprecated: new runs skip it. The install switch is separate. */
  lifecycle: "active" | "deprecated";
}

export interface SkillCaps {
  name_max_chars: number;
  description_max_chars: number;
  content_max_bytes: number;
  /** How many skills one project may write. */
  project_max_skills: number;
}

export interface NewProjectSkill {
  name: string;
  description: string;
  /** The SKILL.md body, without frontmatter. */
  content: string;
  enabled?: boolean;
}

/**
 * Write a skill in the project: a catalog item, installed in the project for the Planner, Workers and Reviewers.
 * The server refuses a bad field or a cap with the reason (400) and a taken name (409). Answers with the project's
 * view of its installs.
 */
export async function addProjectSkill(
  projectId: string,
  skill: NewProjectSkill,
): Promise<ProjectInstalls & { skill: ProjectSkill }> {
  const result = await callV1<ProjectInstalls & { skill: ProjectSkill }>(
    "/api/v1/project_skills/add", { project_id: projectId, skill });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** One skill the project wrote and its SKILL.md body. */
export interface ProjectSkillBody {
  skill: ProjectSkill;
  content: string;
}

export async function fetchProjectSkill(projectId: string, skillId: string): Promise<ProjectSkillBody> {
  const result = await callV1<ProjectSkillBody>(
    "/api/v1/project_skills/get", { project_id: projectId, skill_id: skillId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Change a skill's name, description or body; a bad field is 400, a taken name 409. Switch it with its install. */
export async function updateProjectSkill(
  projectId: string,
  skillId: string,
  fields: Partial<Omit<NewProjectSkill, "enabled">>,
): Promise<ProjectInstalls & { skill: ProjectSkill }> {
  const result = await callV1<ProjectInstalls & { skill: ProjectSkill }>(
    "/api/v1/project_skills/update", { project_id: projectId, skill_id: skillId, fields });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Delete a skill the project wrote: from the catalog and from every project it is installed in. */
export async function deleteProjectSkill(
  projectId: string,
  skillId: string,
): Promise<ProjectInstalls & { deleted: string }> {
  const result = await callV1<ProjectInstalls & { deleted: string }>(
    "/api/v1/project_skills/delete", { project_id: projectId, skill_id: skillId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export type SkillAuthorKind = "operator" | "proposal" | "rollback";

/** One saved version of a project skill. The list leaves out the body. */
export interface SkillVersion {
  version: number;
  name: string;
  description: string;
  sha256: string;
  author_kind: SkillAuthorKind;
  author_ref: string | null;
  reason: string;
  created_at: string;
}

/** The difference between two versions: names, descriptions, and a unified diff of the bodies. */
export interface SkillVersionDiff {
  from_version: number;
  to_version: number;
  name: { from: string; to: string };
  description: { from: string; to: string };
  content: string;
}

export interface SkillVersions {
  skill_id: string;
  current_version: number | null;
  versions: SkillVersion[];
  affected_projects: { project_id: string; project_name: string }[];
  diff: SkillVersionDiff | null;
}

/** List one project skill's versions. Pass both ends of a range to also get their difference. */
export async function fetchSkillVersions(
  projectId: string,
  skillId: string,
  range?: { fromVersion: number; toVersion: number },
): Promise<SkillVersions> {
  const result = await callV1<SkillVersions>("/api/v1/project_skills/versions", {
    project_id: projectId,
    skill_id: skillId,
    ...(range ? { from_version: range.fromVersion, to_version: range.toVersion } : {}),
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface ProjectSkillRollback extends ProjectInstalls {
  skill: ProjectSkill;
  version: number;
  affected_projects: SkillVersions["affected_projects"];
}

/** Write a new version whose content is an older version's. Answers with the project's installs. */
export async function rollbackProjectSkill(
  projectId: string,
  skillId: string,
  version: number,
): Promise<ProjectSkillRollback> {
  const result = await callV1<ProjectSkillRollback>(
    "/api/v1/project_skills/rollback", { project_id: projectId, skill_id: skillId, version });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface SkillLifecycleChange extends ProjectInstalls {
  skill: ProjectSkill;
  affected_projects: SkillVersions["affected_projects"];
}

/** Mark a project skill deprecated. New runs skip it; installs, versions and files stay. The reason is not stored on the skill; it is kept only in the operator action record. */
export async function deprecateProjectSkill(
  projectId: string,
  skillId: string,
  reason?: string,
): Promise<SkillLifecycleChange> {
  const result = await callV1<SkillLifecycleChange>("/api/v1/project_skills/deprecate", {
    project_id: projectId, skill_id: skillId, ...(reason ? { reason } : {}),
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Mark a deprecated project skill active so new runs load it again. */
export async function restoreProjectSkill(projectId: string, skillId: string): Promise<SkillLifecycleChange> {
  const result = await callV1<SkillLifecycleChange>("/api/v1/project_skills/restore", {
    project_id: projectId, skill_id: skillId,
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Characters of skill name plus description a new run of each role would list. A display threshold, not a cap. */
export interface ContextBudget {
  limit: number;
  roles: Record<"planner" | "worker" | "reviewer", { chars: number; skills: number; over: boolean }>;
  /** Plugin-bundled skills are left out of v0. */
  counts_plugin_skills: false;
}

export async function fetchContextBudget(projectId: string): Promise<ContextBudget> {
  const result = await callV1<ContextBudget>("/api/v1/project_skills/context_budget", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** A rate with its 95% Wilson interval; `insufficient` carries the counts only. */
export interface SkillRate {
  state: "ok" | "insufficient";
  value: number | null;
  low: number | null;
  high: number | null;
  n: number;
  successes: number;
}

export interface SkillAverage { avg: number | null; n: number }

export interface SkillUsagePeriod {
  loaded_runs: number;
  /** Null where attempts are not recorded here. */
  loaded_attempts: number | null;
  /** `unknown` counts attempts whose runtime shows no Skill call; they are not in `n` or `rate`. */
  invoked: { count: number; n: number; unknown: number; rate: number | null };
  /** Null where attempts are not recorded here. */
  effect: { first_pass: SkillRate; control: SkillRate; cost: { loaded: SkillAverage; control: SkillAverage } } | null;
}

export type SkillReviewReason = "never_invoked" | "stale" | "divergent";

/** How a project skill (by its current content hash) was loaded and called, and how its attempts fared.
 * Observational data, not a controlled experiment (`note`). */
export interface SkillUsageRow extends SkillUsagePeriod {
  skill_id: string;
  name: string;
  sha256: string;
  lifecycle: string;
  versions: number[];
  comparison: SkillUsagePeriod;
  review: SkillReviewReason[];
  window: { start: string; end: string };
  comparison_window: { start: string; end: string };
  /** When the first attempt was recorded; runs before it have no attempt. */
  coverage_since: string | null;
  note: string;
}

export async function fetchSkillUsage(projectId: string): Promise<SkillUsageRow[]> {
  const result = await callV1<{ skills: SkillUsageRow[] }>("/api/v1/project_skills/usage", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.skills;
}

export type SkillProposalStatus = "pending" | "confirmed" | "confirmed_edited" | "rejected" | "expired" | "superseded";

/** A drafted skill that changes nothing until the operator confirms it. `diff` is the server's comparison with
 * the skill's current version (an update only). */
export interface SkillProposal {
  proposal_id: number;
  project_id: string;
  action: "create" | "update";
  skill_id: string | null;
  name: string;
  description: string;
  why: string;
  evidence: { task: string; step?: string }[];
  proposer: string;
  status: SkillProposalStatus;
  /** The hash of what is shown; Confirm names it, and the server refuses another. */
  content_sha256: string;
  base_sha256: string | null;
  content: string;
  created_at: string;
  expires_at: string;
  decided_at: string | null;
  decision_note: string | null;
  current: { name: string; description: string; sha256: string } | null;
  diff: { name: { from: string; to: string }; description: { from: string; to: string }; content: string } | null;
  /** An update whose skill changed since it was drafted: confirming supersedes it and writes nothing. */
  stale: boolean;
  affected_projects: { project_id: string; project_name: string }[];
}

export interface SkillProposalList {
  mode: "off" | "on";
  proposals: SkillProposal[];
}

export async function fetchSkillProposals(projectId: string): Promise<SkillProposalList> {
  const result = await callV1<SkillProposalList>("/api/v1/project_skills/proposals/list", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Confirm the proposal whose content hash the operator saw. With `fields`, the operator's edit is what is written. */
export async function confirmSkillProposal(
  projectId: string,
  proposalId: number,
  contentSha256: string,
  fields?: { name?: string; description?: string; content?: string },
): Promise<{ proposal: SkillProposal; version: number | null }> {
  const result = await callV1<{ proposal: SkillProposal; version: number | null }>(
    "/api/v1/project_skills/proposals/confirm",
    { project_id: projectId, proposal_id: proposalId, content_sha256: contentSha256, ...(fields ? { fields } : {}) });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function rejectSkillProposal(projectId: string, proposalId: number, reason?: string): Promise<SkillProposal> {
  const result = await callV1<{ proposal: SkillProposal }>("/api/v1/project_skills/proposals/reject", {
    project_id: projectId, proposal_id: proposalId, ...(reason ? { reason } : {}),
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.proposal;
}

export async function restoreSkillProposal(projectId: string, proposalId: number): Promise<SkillProposal> {
  const result = await callV1<{ proposal: SkillProposal }>("/api/v1/project_skills/proposals/restore", {
    project_id: projectId, proposal_id: proposalId,
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.proposal;
}

export async function setSkillProposalMode(projectId: string, mode: "off" | "on"): Promise<"off" | "on"> {
  const result = await callV1<{ project_id: string; mode: "off" | "on" }>(
    "/api/v1/project_skills/proposals/set_mode", { project_id: projectId, mode });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.mode;
}

export async function updateTaskConfig(
  taskId: string,
  fields: { requirement?: string; work_dir?: string; config?: Record<string, unknown> },
): Promise<void> {
  const result = await callV1<{ task_id: string; requirement: string; work_dir: string; status: string;
    config: Record<string, unknown> }>("/api/v1/tasks/configure", { task_id: taskId, ...fields });
  if ("impact" in result) throw new V1Error(202, "unavailable", result.impact);
}

/** One text a task's requirement has had (version 1 is the text it was created with). */
export interface RequirementVersion {
  version: number;
  text: string;
  /** How it came: "created", "task_page", "manager:<channel>". */
  via: string;
  created_at: string;
  /** When the task's Planner had the edit in a turn; null while it has not. */
  delivered_at: string | null;
}

/** What the user added to a running task: a message sent to its Planner, or one the Manager passed on. */
export interface Supplement {
  text: string;
  /** "chat", "manager:<channel>"; "gate" for the conclusion of a user gate. */
  via: string;
  created_at: string;
  /** When the task's Planner had it in a turn; null while it has not. */
  delivered_at: string | null;
}

/** Something the Manager did to a task through its tools (its audit trail), or asked the user to confirm. */
export interface ManagerAction {
  /** The Manager that acted ("manager" is the default one). */
  manager_id?: string;
  created_at: string;
  /** The chat's channel: "web", "lark", "lark_bot", "telegram". */
  channel: string;
  /** The tool, e.g. "looper_task_control". */
  tool: string;
  arguments: Record<string, unknown>;
  risk: "read" | "write" | "high";
  /** "ok", or "needs_confirmation" while it waited for the user's word. */
  status: "ok" | "needs_confirmation";
  confirmation_id: string | null;
  /** The API client (loopercli) it came through, by name; null or absent for none. */
  client_name?: string | null;
}

/** Edit the requirement of a task that has not ended; its Planner, if it runs, gets the edit in a turn. */
export async function editTaskRequirement(taskId: string, requirement: string, expectedVersion?: number): Promise<void> {
  const result = await callV1<{ task_id: string; version: number; requirement: string }>(
    "/api/v1/tasks/requirement_update", { task_id: taskId, requirement,
      ...(expectedVersion === undefined ? {} : { expected_version: expectedVersion }) });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
}

/** Rename a task, in any status; the stored title is returned (one line, at most 60 characters). */
export async function renameTask(taskId: string, title: string): Promise<{ task_id: string; title: string }> {
  const result = await callV1<{ task_id: string; title: string; changed: string[] }>(
    "/api/v1/ops/task_update", { task_id: taskId, title });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return { task_id: result.task_id, title: result.title };
}

/** The roles with a limit in each task: how many of them run at once there. */
export type TaskLimitRole = "worker" | "reviewer";

/** A Worker's or Reviewer's limit in one task: what applies (`value`; `source` "task", "role" or "builtin"), the
 * task's own (null: none) and the default that applies without it (Settings → Roles, else built-in). */
export interface TaskRoleConcurrency extends Sourced<number> {
  task: number | null;
  default: Sourced<number>;
}

/** One task role's Agent Profile (source "task": the task chose it). */
export interface TaskRoleAgents {
  profile: Sourced<EffectiveProfile>;
  /** The runtime type of the role's profile: the prompt mode below applies to "claude-code" only. */
  runtime_type: string;
  /** What the role's runs use on Claude Code; source "task" (the task chose it), "role" or "builtin". */
  system_prompt_mode: Sourced<SystemPromptMode>;
}

/** A Worker's or Reviewer's: also how many run at once in the task. */
export interface TaskLimitedRoleAgents extends TaskRoleAgents {
  concurrency: TaskRoleConcurrency;
}

export type TaskAdvisorState = "pending" | "planner" | "user" | "off" | "defaulted" | null;
export type TaskAdvisorCode = "not_chosen" | "incompatible" | "declined" | null;

export interface TaskAdvisorCompatibleProfile {
  profile_id: string;
  name: string;
  compatible: boolean;
  reasons: string[];
}

export interface TaskAdviceCheckView {
  override_profile_id: string | null;
  profile: EffectiveProfile | null;
  source: "user" | "role" | "builtin";
  error?: string | null;
  reasons?: string[];
  compatible_profiles: TaskAdvisorCompatibleProfile[];
}

export interface TaskAdvisorView {
  state: TaskAdvisorState;
  code: TaskAdvisorCode;
  reason: string | null;
  legacy: boolean;
  profile: EffectiveProfile | null;
  source: string | null;
  error?: string | null;
  reasons?: string[];
  default_profile: EffectiveProfile | null;
  default_source: "project" | "role" | "builtin" | null;
  default_error?: string | null;
  default_reasons?: string[];
  compatible_profiles: TaskAdvisorCompatibleProfile[];
  advice_check: TaskAdviceCheckView;
}

/** Each task role's Agent Profile, and the Worker's and Reviewer's limits, for one task, with where each comes from. */
export interface TaskAgents {
  /** The most the task's own limit may be (it is not capped by anything else). */
  concurrency_max: number;
  /** False once the task has completed: its choices are shown, not changed. A failed, stopped or cancelled task
   * still changes them, and its restart runs with them. */
  editable: boolean;
  roles: {
    planner: TaskRoleAgents;
    worker: TaskLimitedRoleAgents;
    reviewer: TaskLimitedRoleAgents;
  };
  /** Present only when the task's project has advisor enabled. */
  advisor?: TaskAdvisorView;
}

/** The task's own choices to change; null drops one, and the settings layers apply again. */
export interface TaskAgentsUpdate {
  /** An Agent Profile's profile_id (or name) per role. */
  profiles?: Partial<Record<TaskRole, string | null>>;
  /** A value that is not a number goes as typed, so the server's reason shows. */
  concurrency?: Partial<Record<TaskLimitRole, number | string | null>>;
  /** Append or replace per role, on Claude Code; null drops the task's choice. */
  system_prompt_modes?: Partial<Record<TaskRole, SystemPromptMode | null>>;
}

/** Change the task's own Agent Profiles or Worker and Reviewer limits. Resolves to its agents as saved, and, after a
 * profile change, when the new profile applies. */
export async function setTaskAgents(
  taskId: string,
  changes: TaskAgentsUpdate,
): Promise<{ agents: TaskAgents; note?: string }> {
  const data = await callV1<{ task_id: string; agents: TaskAgents; note?: string }>(
    "/api/v1/tasks/agents", { task_id: taskId, ...changes });
  if ("status" in data) throw new V1Error(202, "unavailable", data.impact);
  return { agents: data.agents, note: data.note };
}

/** Set or clear a task's advisor or advice_check Agent Profile (source is always "user"). */
export async function setTaskAdvisorProfile(
  taskId: string,
  params: { profile_id: string | null; role?: "advisor" | "advice_check"; reason?: string },
): Promise<{ agents: TaskAgents }> {
  const data = await callV1<{ task_id: string; agents: TaskAgents; result: Record<string, unknown> }>(
    "/api/v1/tasks/advisor_profile", { task_id: taskId, ...params });
  if ("status" in data) throw new V1Error(202, "unavailable", data.impact);
  return { agents: data.agents };
}

/** A consult of the advisor about one step (the advisor RFC): where it came from and for which attempt, how it
 * ended, the advisor's conclusions, what the Planner took of them, and whether that attempt passed. */
export interface AdvisorConsult {
  id: number;
  step_id: string | null;
  source: "checkpoint" | "optional" | "ladder" | null;
  kind: string | null;
  attempt: number | null;
  state: "drafting" | "linting" | "asking" | "needs_info" | "answered" | "blocked" | "failed" | "over_budget";
  failure: string | null;
  rounds: number;
  returns: number;
  spent_usd: number;
  status: "answered" | "needs_info" | "out_of_scope" | null;
  /** The checks its request failed, by stage and category, with how many times; never where they matched. */
  checks: { stage: string; category: string; count: number }[];
  answers: { question_id: string; conclusion: string; confidence: string | null }[];
  adoption: "adopted" | "partial" | "rejected" | null;
  unlocked: boolean | null;
  /** The request that was sent (only one that passed every check; never its bindings); null when none was. */
  question: AdviceRequestView | null;
  /** The advisor's last questions back. */
  needs_info: { id: string; question: string; why?: string; blocking?: boolean }[];
  /** The advisor's answer, as parsed; null when none came. */
  advice: AdviceView | null;
  /** What the Planner said of each point it took or left, and why. */
  adoption_items: { ref: string | null; use: string | null; why: string }[];
  created_at: string;
  finished_at: string | null;
  duration_s: number | null;
}

/** A request sent to the advisor (AdviceRequest v1), as the consult card shows it. */
export interface AdviceRequestView {
  kind?: string;
  problem?: string;
  goal?: string;
  acceptance?: string[];
  constraints?: string[];
  stack?: string[];
  attempts?: { approach: string; signal?: string; learned?: string }[];
  artifacts?: { kind: string; lang?: string; content: string }[];
  questions?: { id: string; text: string }[];
  options?: { id: string; summary: string; pros?: string; cons?: string }[];
  prior_rounds?: { needs_info_id: string; answer: string }[];
}

/** The advisor's answer (AdviceResponse v1), as the consult card shows it. */
export interface AdviceView {
  status: "answered" | "needs_info" | "out_of_scope";
  answers: { question_id: string; conclusion: string; basis: string[]; confidence: string; assumptions: string[] }[];
  options: { id: string; verdict: string; why: string }[];
  next_steps: { id: string; action: string; verify: string }[];
  risks: string[];
}

export type FileDeliveryStatus = "sent" | "permission_missing" | "failed" | "skipped_too_large";

export interface FileDeliveryDetail {
  status: FileDeliveryStatus;
  filename: string;
  byte_size: number;
  channel_id: string;
  external_id?: string;
  file_key?: string;
  error_code?: number;
  error?: string;
  operator_note?: string;
  sha256?: string;
  dedupe_key?: string;
  recorded_at?: string;
}

export interface TaskDeliveryStatus {
  state: "delivered_full" | "delivered_partial" | "delivery_failed" | "not_applicable";
  parts_sent: number;
  parts_total: number;
  chars_sent: number;
  chars_total: number;
  in_progress: boolean;
  budget_seconds: number | null;
  wind_down_seconds: number | null;
  remaining_seconds: number | null;
  budget_exhausted: boolean;
  failed_message: string | null;
  file_delivery_status?: FileDeliveryStatus;
  file_delivery?: FileDeliveryDetail;
}

export interface TaskDetail extends TaskInfo {
  delivery?: TaskDeliveryStatus | null;
  workflow?: Workflow | null;
  /** The task template the task was created from, as it said then; null for none. */
  template?: {
    key: string;
    name: string;
    updated_at: string;
    inputs: { key: string; label: string; value: string }[];
    planner_instructions: string;
  } | null;
  /** The task's own title, "" when it has none (then `name` is its goal id or its requirement's first line). */
  title?: string;
  /** The API client the task was created through; null for none. */
  client?: { id: string; name: string } | null;
  work_dir: string;
  config: Record<string, unknown>;
  origin_channel_id: string;
  result_summary: string | null;
  process_record?: {
    sections: Record<"Roles" | "Reviews" | "Verification" | "Escalations", string[]> & { Runs?: string[] };
    remote_safety: string;
    omitted: number;
  } | null;
  error: string | null;
  /** "task_budget": the task failed at its project's task spend cap and can continue with a higher one. */
  fail_kind: "task_budget" | "quota_exhausted" | "environment" | "planner_request_cap" | null;
  /** Present only with active failure handling or retained failure history. */
  holds?: import("./api-task-failures").FailureHold[];
  /** Present while a model API connection failure pauses this task or waits for an operator. */
  network_pause?: {
    id: number;
    state: "paused" | "waiting_user";
    reason: string;
    started_at: string;
    deadline: string;
  };
  /** The task's spend cap (USD): its own, else its project's per task; null for none. */
  task_budget_usd: number | null;
  /** The task's own cap (a scheduled run's), raised alone when it continues at its cap; null for none. */
  own_budget_usd: number | null;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
  /** The current attempt's end, including Stop; null before it ends or for a legacy task. */
  attempt_ended_at: string | null;
  steps: TaskStep[];
  /** The task journal, oldest first: what happened in the task that later agents and sessions need. */
  journal?: JournalEntry[];
  /** The Planner's progress notes, newest first (absent before the API gave them). */
  progress?: ProgressNote[];
  /** The Agent Profile the task chose for some of its roles, over every settings layer; {} when none. */
  profile_overrides?: Partial<Record<TaskRole, AgentProfile>>;
  /** Every version of an edited requirement, oldest first; empty for one never edited. */
  requirement_versions?: RequirementVersion[];
  /** What the user added to the task while it ran, oldest first. */
  supplements?: Supplement[];
  /** What the Manager did to the task through its tools, newest first. */
  manager_actions?: ManagerAction[];
  /** Each task role's Agent Profile, and the Worker's and Reviewer's limits, with where each comes from; null when it
   * cannot be read. */
  agents: TaskAgents | null;
  /** The roles the task's Planner defined for its steps, in the order it first defined them. */
  roles: PlannerRole[];
  /** The built-in Worker's and Reviewer's numbers in the task, beside the roles'. */
  builtin_role_stats: { worker: RoleStats; reviewer: RoleStats };
  /** The user gates of its plan, in plan order; their discussions are at `fetchGateThread`. */
  gates: UserGate[];
  /** Wait steps in plan order. */
  waits?: TaskWait[];
  /** The role each Worker and Reviewer run that ran as one ran as, by agent id; absent in a task without such runs. */
  run_roles?: Record<string, RunRole>;
  /** Its Planner's consults of the advisor, oldest first, and their one-line summary; only in a task with some. */
  advisor?: { consults: AdvisorConsult[]; summary: string };
  /** Its steps' git worktrees, in a project whose parallel steps work in worktrees of their own; null (or absent)
   * when it had none. */
  step_workspaces?: TaskWorkspaces | null;
  /** Its workspace and how it runs there (absent from an older server). */
  task_workspace?: TaskWorkspaceView;
  /** Its agent room in numbers; null when it cannot be read. The messages are at `fetchTaskRoom`. */
  room?: RoomSummary | null;
}

/** Where a step's worktree stands: its step works in it ("active"), its branch is being merged, was merged, could
 * not be merged ("unmerged", with `merge_error`), or it was dropped ("discarded"). */
export type StepWorkspaceState = "active" | "merging" | "merged" | "unmerged" | "discarded";
export type MergeError = "conflict" | "local_changes" | "branch_changed" | "step_branch_changed" | "git_failed";

/** A step's git worktree: a branch of its own, merged into the task directory's branch when the step is accepted. */
export interface StepWorkspace {
  id: number;
  step_id: string;
  /** Its step's label. */
  step_key: string;
  branch: string;
  /** The task directory's branch it merges into, without refs/heads/. */
  target_branch: string;
  /** Where its branch starts; a checkpoint of the task directory's pending changes when `checkpoint`. */
  base_commit: string;
  checkpoint: boolean;
  result_commit: string | null;
  /** The merge commit on the task directory's branch; null until there is one (none for a step that changed nothing). */
  merge_commit: string | null;
  state: StepWorkspaceState;
  merge_error: MergeError | null;
  /** The files that conflicted or were in the way, when it could not be merged. */
  merge_files: string[];
  /** What kept it from merging, as git said it; "" otherwise. */
  detail: string;
  /** The paths linked back to the task directory's in it. */
  links: string[];
  path: string;
  /** When its directory and branch were removed; null while either is there. */
  removed_at: string | null;
  /** The user may discard it while its task is not running. */
  discardable: boolean;
}

/** A command, run in the task directory, that undoes some of what the task did to its branch. */
export interface UndoCommand {
  what: string;
  command: string;
}

export interface TaskWorkspaces {
  /** The task directory's branch and its commit when the task dispatched its first step; null when not recorded. */
  start: { branch: string; commit: string } | null;
  /** Oldest first; a step retried after a failed merge has more than one. */
  workspaces: StepWorkspace[];
  undo: UndoCommand[];
}

// --- A task's agent room: the messages its Planner and its steps' seats send each other (read only here) ---

/** Whether a seat has a run now ("online", or "waiting" for room in its task), had one ("offline"), has not started
 * ("planned") or was dropped with its step before it ran. */
export type RoomPresence = "online" | "waiting" | "offline" | "planned" | "dropped" | "consulting";

/** What members post (info, question, answer, interface, announce); Looper writes notices (to a seat) and
 * escalations (to the Planner). */
export type RoomMessageKind = "info" | "question" | "answer" | "interface" | "announce" | "notice" | "escalation";

/** Why Looper wrote a notice or an escalation. */
export type RoomReason = "ping_pong" | "ping_pong_circuit_break" | "consult_fallback" | "interface_changed" | "room_full" | "watch";

export type RoomDeliveryState = "pending" | "steered" | "woken" | "resumed" | "queued" | "circuit_broken" | "suppressed" | "ignored";
export type RoomResolvedBy = "peer" | "coordinator" | "operator" | "timed_out" | null;

/** A step's seat: `<role>@<step key>` (worker@s2, backend_rd@s2, reviewer@s2). Gates have none; the Planner is not
 * listed. */
export interface RoomSeat {
  seat: string;
  role: string;
  kind: "work" | "review";
  step: string;
  step_status: string;
  presence: RoomPresence;
  /** Since when its run is online or waiting. */
  since?: string;
}

export interface RoomMessage {
  id: number;
  /** A seat, "planner" or "looper". */
  from: string;
  /** "all", or the seats, roles and "planner" it is for. */
  to: "all" | string[];
  kind: RoomMessageKind;
  body: string;
  /** The message it answers or follows up. */
  reply_to?: number;
  files?: string[];
  commits?: string[];
  reason?: RoomReason;
  /** How it came other than posted by its sender's run: the Planner's reply in a [ROOM] turn, Looper's own, a
   * consult of an offline seat, or mirrored from direct operator chat. */
  via?: "planner_reply" | "looper" | "consult" | "operator_direct";
  /** Root message id for multi-turn collaboration threads. */
  thread_id?: number;
  /** Exchange round number inside the thread. */
  round_no?: number;
  /** Wake-on-mention delivery outcome. */
  delivery_state?: RoomDeliveryState;
  /** Deterministic thread resolution actor. */
  resolved_by?: RoomResolvedBy;
  /** Question ids answered by this message. */
  answers_ids?: number[];
  at: string;
  /** A Reviewer's question or answer, which the Planner sees too. */
  cc_planner: boolean;
  /** A question with an answer. */
  answered: boolean;
}

export interface RoomCounts {
  messages: number;
  by_kind: Partial<Record<RoomMessageKind, number>>;
  questions: number;
  unanswered: number;
}

/** A step's messages: those its seats sent, those addressed to them, and the questions they asked or were asked that
 * have no answer. */
export interface RoomStepCounts {
  sent: number;
  received: number;
  unanswered: number;
}

/** A task's room in numbers, as the task detail has it. */
export interface RoomSummary {
  /** Its project has the room on (the default). */
  enabled: boolean;
  counts: RoomCounts;
  /** By step key; only the steps with any. */
  by_step: Record<string, RoomStepCounts>;
}

export interface RoomView extends RoomSummary {
  seats: RoomSeat[];
  /** Oldest first: the newest `limit` (500 at most), or with `after` the newer ones only. */
  messages: RoomMessage[];
  /** Older messages than these are not in it (with `after`: more newer ones than `limit`). */
  more: boolean;
  consults: {
    total: number;
    answered: number;
    by_reason: Record<string, number>;
    cost_usd: number;
    list: {
      seat: string;
      questions: number[];
      state: "queued" | "running" | "answered" | "fallback" | "failed";
      reason: string | null;
      read_only: "runtime" | "snapshot" | null;
      denied_writes: number;
      cost_usd: number | null;
      at: string | null;
    }[];
  };
}

/** The task's room: its seats, its numbers and its messages; with `after` (a message id) only the newer ones. */
export async function fetchTaskRoom(
  taskId: string,
  { signal, ...filters }: { kind?: RoomMessageKind; from?: string; unanswered?: boolean; after?: number;
    limit?: number; signal?: AbortSignal } = {},
): Promise<RoomView> {
  const result = await callV1<RoomView>("/api/v1/tasks/room_view", { task_id: taskId, ...filters }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Where a user gate stands: "pending" until its dependencies are done, "open" (waiting for the user's first word),
 * "discussing", then "passed" (closed with conclusions) or "cancelled"; "skipped" when a replan dropped it before
 * it opened. */
export type GateState = "pending" | "open" | "discussing" | "passed" | "cancelled" | "skipped";

/** JSON dependency conditions, with step ids as leaves. */
export type Condition = string
  | { step: string; on: "completed" | "verified" | "passed" }
  | { all_of: Condition[] }
  | { any_of: Condition[] }
  | { k_of: number; of: Condition[] };
export type ConditionState = "satisfied" | "pending" | "unsatisfiable";

export interface TaskWait {
  step: string;
  step_id: string;
  state: "pending" | "waiting" | "ready" | "timed_out" | "cancel_requested" | "done" | "failed" | "skipped";
  outcome: "ready" | "resumed" | "proceeded" | "cancelled" | null;
  topic: string;
  check: { type: "github_pr"; repo: string; number: number; ready_when: "head_changed" | "checks_finished" | "new_comments" }
    | { type: "command"; command: string } | null;
  every_seconds: number | null;
  opened_at: string | null;
  due_at: string | null;
  deadline_at: string | null;
  next_check_at: string | null;
  last_checked_at: string | null;
  checks: number;
  last_result: "ready" | "not_ready" | "error" | null;
  last_output: string;
  last_error: string;
  resolution: string;
  notice: "sent" | "dashboard" | "failed" | null;
  closed_at: string | null;
  depends_on: string[];
  ready_when?: Condition | null;
  ready_state?: ConditionState | null;
}

async function moveWait(taskId: string, step: string, action: "resume" | "cancel"): Promise<TaskWait> {
  const result = await callV1<{ task_id: string; wait: TaskWait }>(
    `/api/v1/waits/${action}`, { task_id: taskId, step });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.wait;
}

export const resumeWait = (taskId: string, step: string) => moveWait(taskId, step, "resume");
export const cancelWait = (taskId: string, step: string) => moveWait(taskId, step, "cancel");

export interface WaitSetting {
  value: number;
  default: number;
  min: number;
  max: number;
  source: "setting" | "built-in";
}

export interface WaitSettings {
  max_wait_seconds: WaitSetting;
  min_check_seconds: WaitSetting;
}

export type WaitSettingsUpdate = Partial<Record<keyof WaitSettings, number | null>>;

export async function getWaitSettings(): Promise<WaitSettings> {
  const result = await callV1<WaitSettings>("/api/v1/wait_settings/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateWaitSettings(body: WaitSettingsUpdate): Promise<WaitSettings> {
  const result = await callV1<WaitSettings>("/api/v1/wait_settings/update", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** One question a gate asks the user; code numbers them q1, q2, ... */
export interface GateAgendaItem {
  id: string;
  question: string;
  /** Answers the user may pick with one click; [] for a free answer. */
  options: string[];
  status: "open" | "resolved" | "dropped";
  answer: string;
}

/** What a gate that passed settled, what its Planner assumes without the user's word, and what is still open. */
export interface GateSummary {
  decisions: string[];
  assumptions: string[];
  open: string[];
}

/** A step of the plan that waits for the user: a topic and the questions only the user can answer. */
export interface UserGate {
  /** The step's label (TaskStep.step_key); the gate's routes take it. */
  step: string;
  step_id: string;
  state: GateState;
  topic: string;
  agenda: GateAgendaItem[];
  /** What the Planner found that the user should know; "" for nothing. */
  findings: string;
  /** Set once it passed. */
  summary: GateSummary | null;
  /** Why it was cancelled; "" otherwise. */
  resolution: string;
  /** It passed because the user ended the discussion. */
  ended_by_user: boolean;
  /** The steps the turn that closed it added, dropped and stopped. */
  plan_change: { added: string[]; dropped: string[]; stopped: string[] } | null;
  /** The ids of the steps it waits for before it opens. */
  depends_on: string[];
  ready_when?: Condition | null;
  ready_state?: ConditionState | null;
  /** While it waits: for the user's word, or for the Planner to take the user's messages; null otherwise. */
  waiting_on: "user" | "planner" | null;
  /** How many of the user's messages a failed Planner turn had and no later turn has taken. While no newer message
   * waits for the Planner, `waiting_on` is then "user": an automatic retry may still deliver them, and the user's
   * next message sends them again. */
  not_delivered: number;
  /** When the Planner tries those messages again on its own; null when no retry is left (or none failed). */
  retry_at: string | null;
  turns: number;
  reminders: number;
  opened_at: string | null;
  first_reply_at: string | null;
  closed_at: string | null;
  /** The chat the gate's messages go to besides its task page; null when they go to no chat (a dashboard task with
   * no gate target in Settings → Channels). */
  channel_posts: GateChannelPosts | null;
}

/** A channel gate messages can go to. */
export type GateChannel = "lark" | "lark_bot" | "telegram";

/** How the gate's own messages fared in its chat. */
export interface GateChannelPosts {
  channel: GateChannel;
  /** The chat in words, e.g. "Lark group oc_123". */
  target: string;
  sent: number;
  failed: number;
  /** Why the latest message that failed could not be sent; null when none failed. */
  last_error: string | null;
}

/** One message of a gate's discussion: the user's, the Planner's, or Looper's own note. */
export interface GateMessage {
  id: number;
  role: "user" | "planner" | "looper";
  /** user: "message" or "end" (ended the discussion); planner: "reply"; looper: what happened to the gate,
   * "error" when the Planner could not take the user's messages, "late" for a message the user wrote while the gate
   * was closing (it became a supplement to the task). */
  kind: "message" | "end" | "reply" | "opened" | "updated" | "reminder" | "cancelled" | "closed" | "resumed" | "error"
    | "late";
  text: string;
  /** Who wrote it in a group chat; null otherwise. */
  author: string | null;
  /** Where the user wrote it: "dashboard", "lark", "lark_bot", "telegram" or "manager:<channel>". */
  via: string | null;
  /** The agenda item and option the user picked with an option button. */
  agenda_item: string | null;
  option: string | null;
  created_at: string;
}

/** The most characters one message in a gate may have. */
export const GATE_MESSAGE_MAX_CHARS = 8000;

/** A gate's discussion, oldest first. */
export async function fetchGateThread(
  taskId: string,
  step: string,
  signal?: AbortSignal,
): Promise<{ task_id: string; gate: UserGate; messages: GateMessage[] }> {
  const result = await callV1<{ task_id: string; gate: UserGate; messages: GateMessage[] }>(
    "/api/v1/ops/gates/messages", { task_id: taskId, gate: step }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** What the server did with a message in a gate: "queued" for the Planner's next turn, or "kept" because the task is
 * not running (the Planner gets it when the task starts again). */
export interface GatePosted {
  task_id: string;
  gate: UserGate;
  message: GateMessage;
  delivered: "queued" | "kept";
}

async function postGate(taskId: string, step: string, action: "messages" | "end", body: object): Promise<GatePosted> {
  const result = await callV1<GatePosted>(
    `/api/v1/ops/gates/${action === "messages" ? "reply" : "end"}`, { task_id: taskId, gate: step, ...body });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** The user's message in a gate that waits for them; an option button sends its option as the text, with the
 * agenda item it answers. 409 once the gate no longer waits or the task completed. */
export function postGateMessage(
  taskId: string,
  step: string,
  message: { text: string } | { text: string; agenda_item: string; option: string },
): Promise<GatePosted> {
  return postGate(taskId, step, "messages", message);
}

/** End a gate's discussion: the Planner's next turn must close it with the conclusions so far, its open questions
 * becoming assumptions. */
export function endGateDiscussion(taskId: string, step: string, text = ""): Promise<GatePosted> {
  return postGate(taskId, step, "end", text.trim() ? { text } : {});
}

/** One role's numbers in a task: its runs, the live steps it ran (a review role: reviewed), and the reviews of its
 * work (a review role's: its own). A rate is null before there is anything to count. */
export interface RoleStats {
  runs: number;
  running: number;
  cost_usd: number;
  /** Finished runs whose reply broke the reply contract, and their share of the finished runs. */
  contract_violations: number;
  contract_violation_rate: number | null;
  steps: number;
  accepted: number;
  failed: number;
  retries: number;
  reviews: { passed: number; not_passed: number };
  review_pass_rate: number | null;
}

/** The role a Worker or Reviewer run ran as: one its task's Planner defined, at the version the run started with. */
export interface RunRole {
  id: string;
  kind: "work" | "review";
  version: number;
}

/** Who wrote a version of a task's role: its Planner, or the user on the task page (the Planner cannot change a
 * role whose current version is the user's). */
export type RoleVia = "planner" | "user";

/** A catalog item a role or a template names; its runs load it besides the built-in role's installs while it is
 * installed for roles (an install's "task_role"). kind and name are null for one the catalog no longer has. */
export interface RoleItem {
  id: string;
  kind: LibraryKind | null;
  name: string | null;
  description?: string;
}

/** A role a task's Planner defined: "work" runs a step in the built-in Worker's place; "review" reviews a step
 * after the built-in Reviewer passed it, and both must pass. */
export interface PlannerRole {
  /** Unique in the task. */
  id: string;
  kind: "work" | "review";
  /** Its current version; each new definition is one more. */
  version: number;
  /** null: the profile the step's built-in role of its kind would get. One the project no longer allows
   * (allowed false) counts as none. */
  profile: { profile_id: string; name: string; allowed: boolean } | null;
  role_prompt: string;
  /** null: the working-style part of the harness that applies. */
  harness: string | null;
  reason: string;
  created_at: string;
  /** Who wrote the current version. */
  via: RoleVia;
  /** The project role template the current version was copied from, by key. */
  template: string | null;
  /** The catalog items the current version names. */
  items: RoleItem[];
  /** Every version, oldest first. */
  versions: { version: number; created_at: string; reason: string; via: RoleVia; template: string | null; sha256: string }[];
  /** The labels of the live steps that name it. */
  steps: string[];
  stats: RoleStats;
}

/** A task role's whole definition as the user writes it on the task page; its kind stays. null harness: the working
 * style that applies; null profile: as the built-in role of its kind. */
export interface TaskRoleEdit {
  role_prompt: string;
  harness: string | null;
  /** One the project allows its Planners (its list, or any while the list is empty) that can run the kind. */
  profile_id: string | null;
  /** Item ids, each installed for roles in the project; left out keeps the current ones. */
  items?: string[];
}

/** Write `fields` as a new version of the task's role `key`, by the user; its Planner hears of it. Fails for a
 * completed task, or a definition that changes nothing. */
export async function editTaskRole(
  taskId: string,
  key: string,
  fields: TaskRoleEdit,
): Promise<{ id: string; version: number; changed: string[] }> {
  const result = await callV1<{ task_id: string; id: string; kind: "work" | "review"; version: number;
    via: "user"; changed: string[] }>("/api/v1/tasks/role_update", { task_id: taskId, key, ...fields });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** What a task journal entry records; code writes each when its event happens. */
export type JournalKind =
  | "step_accepted"
  | "step_failed"
  | "step_retry"
  | "decision"
  | "supplement"
  | "session_switch"
  | "handoff"
  | "progress"
  | "profile_choice"
  | "concurrency_change"
  | "role_defined"
  | "gate_opened"
  | "gate_updated"
  | "gate_cancelled"
  | "failure_hold"
  | "gate_closed";

/** Where a task stood, as its Planner said with a decision or a periodic check. */
export interface ProgressNote {
  done: string;
  now: string;
  next: string;
  risks: string;
  estimate: string;
  /** When the note was kept. */
  at: string;
}

/** One event of a task that later agents and sessions need: a step's outcome with its agents' learnings, a
 * Planner decision, a user instruction, a new Planner session or the handoff before it. */
export interface JournalEntry {
  id: number;
  /** "" for an entry of the whole task. */
  step_id: string;
  /** The Planner's label for the step; "" for an entry of the whole task or when the step is gone. */
  step_key: string;
  kind: JournalKind;
  summary: string;
  learnings: string[];
  created_at: string;
}

/** One acceptance check bound to a criterion (1-based). Omitted on a step that has none. */
export interface AcceptanceCheck {
  id: string;
  criterion: number;
  type: "command" | "artifact";
  command: string;
  timeout_seconds: number;
  required: boolean;
  network: boolean;
  protect: string[];
  artifact?: string[];
}

/** A review role a step names. */
export interface StepReviewRole {
  role: string;
  required: boolean;
  version: number | null;
}

/** The review role a step in review waits for; null while it waits for the built-in Reviewer, or is not in review. */
export function reviewingRole(step: TaskStep): StepReviewRole | null {
  if (step.review_stage !== "role" || step.review_position == null) return null;
  return step.review_roles[step.review_position] ?? null;
}

export interface TaskStep {
  id: string;
  task_id: string;
  step_index: number;
  /** The Planner's label for the step, unique within the task. */
  step_key: string;
  /** "gate": a user gate; "wait": time or a check; "review": a workflow panel member reviewing `reviews`. */
  kind: "work" | "gate" | "wait" | "review";
  instruction: string;
  /** How to tell the step is done, as the Planner wrote it; checked by its Worker and its Reviewer. */
  acceptance_criteria: string[];
  /** Omitted when the step has none, so a task without checks stays as it was. */
  checks?: AcceptanceCheck[];
  target_files: string[];
  /** The ids of the steps it needs before it starts. */
  depends_on: string[];
  ready_when?: Condition | null;
  ready_state?: ConditionState | null;
  accept_when?: Condition | null;
  accept_state?: ConditionState | null;
  reviews?: string | null;
  /** pending, dispatched, deciding, completed (in review), verified, failed or skipped (dropped by a replan); a gate
   * is waiting_user while it waits, verified once it passed or was cancelled. A wait is waiting until the Planner
   * settles it, then verified, failed or skipped. */
  status: string;
  /** Whether a Reviewer must pass it. */
  review: boolean;
  /** The role its Worker runs as; null: the built-in Worker. */
  role_key: string | null;
  /** The version of that role its latest attempt ran with; null before it ran as one. */
  role_version: number | null;
  /** The roles that review it after the built-in Reviewer passed it, in order; each blocks the step (required) or
   * only advises the Planner, and version is the one its latest review ran with (null before one ran). */
  review_roles: StepReviewRole[];
  /** Which review a step in review waits for: the built-in Reviewer's or a review role's, the one at
   * review_position in review_roles. */
  review_stage: "builtin" | "role" | null;
  review_position: number | null;
  retries: number;
  worker_id: string | null;
  reviewer_id: string | null;
  result: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
  /** The last time it went to review or ended; a step running again keeps it. */
  completed_at: string | null;
  /** When its run was first dispatched, kept through its retries and reviews; null while it is not started (again,
   * after a restart), and for a step from before starts were kept. */
  started_at: string | null;
}

export interface ActivityEvent {
  seq: number;
  task_id: string;
  worker: string | null;
  kind: string;
  summary: string | null;
  detail?: string | null;
  metadata: Record<string, unknown> | null;
  input_tokens: number | null;
  output_tokens: number | null;
  created_at: string;
}

export type ConversationEvent = Pick<ActivityEvent, "seq" | "worker" | "kind" | "summary" | "created_at">;

export class TaskDetailError extends Error {
  readonly status: number;
  constructor(status: number) {
    super(`task detail ${status}`);
    this.status = status;
  }
}

export async function fetchTaskDetail(taskId: string, signal?: AbortSignal): Promise<TaskDetail> {
  try {
    const result = await callV1<TaskDetail>("/api/v1/tasks/detail", { task_id: taskId }, { signal });
    if (result.status === "needs_confirmation" && "confirmation_id" in result) throw new TaskDetailError(202);
    return result as TaskDetail;
  } catch (error) {
    if (error instanceof V1Error) throw new TaskDetailError(error.status);
    throw error;
  }
}

export async function fetchTaskActivity(
  taskId: string,
  since = 0,
  limit = 100,
): Promise<{ activity: ActivityEvent[] }> {
  const data = await callV1<{ activity: ActivityEvent[] }>("/api/v1/tasks/activity", { task_id: taskId, since, limit });
  if ("status" in data) throw new V1Error(202, "unavailable", data.impact);
  return data;
}

/** A window of a task's events or conversation, oldest first: the latest ones, or those just before `before`. */
export interface EventWindow<T = ActivityEvent> {
  events: T[];
  hasMore: boolean;
}

/** The latest events of a task (1000), or those just before the seq `before`. */
export async function fetchTaskActivityWindow(
  taskId: string,
  before?: number,
  signal?: AbortSignal,
): Promise<EventWindow> {
  const data = await callV1<{ activity: ActivityEvent[]; has_more?: boolean }>(
    "/api/v1/tasks/activity", { task_id: taskId, before }, { signal });
  if ("status" in data) throw new V1Error(202, "unavailable", data.impact);
  return { events: data.activity, hasMore: !!data.has_more };
}

/** The latest messages of a task's conversation (1000), or those just before the seq `before`. */
export async function fetchTaskConversation(
  taskId: string,
  before?: number,
  signal?: AbortSignal,
): Promise<EventWindow<ConversationEvent>> {
  const data = await callV1<{ rows: ConversationEvent[]; has_more: boolean }>(
    "/api/v1/tasks/conversation", { task_id: taskId, before }, { signal });
  if ("status" in data) throw new V1Error(202, "unavailable", data.impact);
  return { events: data.rows, hasMore: data.has_more };
}

export interface RunModeSelection {
  outside_mode: boolean;
  mode_id: string;
  use_id: string;
  assigned_profile_id: string | null;
  chosen_profile_id: string;
  source: "planner" | "role" | "operator" | "user";
  runtime_differs: boolean | null;
  provider_differs: boolean | null;
}

/** One run of a task as `runs.for_task` answers: no prompts, metadata body or events. */
export interface TaskRunRow {
  mode_selection?: RunModeSelection | null;
  id: number;
  role: TaskRole | "explorer";
  agent_id: string;
  step_id: string | null;
  status: LlmRecord["status"];
  created_at: string;
  runtime: { type: string | null; name: string | null };
  model: string | null;
  effort: string | null;
  profile: { name: string | null; source: SettingSource | null };
  /** The role its task's Planner defined that it ran as; null for a built-in role's run. */
  task_role?: RunRole | null;
  /** What kind of run it is (an advisor's or a judge's run among the Planner's), and the run that started it. */
  kind?: string | null;
  parent_record_id?: number | null;
}

/** A task's Planner, Worker and Reviewer runs, oldest first, in one compact request. */
export async function fetchTaskRuns(taskId: string, signal?: AbortSignal): Promise<TaskRunRow[]> {
  const result = await callV1<{ runs: TaskRunRow[] }>("/api/v1/runs/for_task", { task_id: taskId }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.runs;
}

export interface RunTreeCost {
  subscription_usd: number | null;
  api_usd: number | null;
}
export interface RunTreeNode {
  id: number;
  agent_id?: string | null;
  seat?: string | null;
  kind: string;
  parent_record_id: number | null;
  spawner: { role: string | null; seat: string | null };
  reason: string;
  model: string | null;
  status: string;
  started_at: string;
  ended_at: string | null;
  own_cost: RunTreeCost;
  subtree_cost: RunTreeCost;
  result_summary: string | null;
  result_verified: boolean | null;
  failure_class: string | null;
  failure_cause: string | null;
  state: string | null;
  delivery: string | null;
  cancel_reason: string | null;
  parent_spend_known: boolean | null;
  wait_intervals: { started_at: string; ended_at: string | null }[];
}
export async function fetchRunTree(taskId: string, signal?: AbortSignal): Promise<{ task_id: string; nodes: RunTreeNode[] }> {
  const result = await callV1<{ task_id: string; nodes: RunTreeNode[] }>("/api/v1/runs/tree", { task_id: taskId }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export function streamTaskActivity(
  taskId: string,
  since: number,
  onEvent: (event: ActivityEvent) => void,
  onDone?: () => void,
): () => void {
  const abortController = new AbortController();
  const signal = abortController.signal;
  let cursor = since;
  let done = false;
  (async () => {
    try {
      while (!signal.aborted && !isSessionEnded() && !done) {
        try {
          const pending = await streamV1<ActivityEvent | Record<string, never>>(
            "/api/v1/tasks/activity_stream", { task_id: taskId, since: cursor }, ({ event, data }) => {
              if (event === "done") done = true;
              else if (event === "activity" && "seq" in data && data.seq > cursor) {
                cursor = data.seq;
                onEvent(data as ActivityEvent);
              }
            }, { signal });
          if (pending) throw new V1Error(202, "unavailable", pending.impact);
        } catch (error) {
          if (signal.aborted || error instanceof SessionEndedError || (error instanceof V1Error && error.status < 500)) throw error;
          console.error("Activity SSE error:", error);
        }
        if (!signal.aborted && !isSessionEnded() && !done) await new Promise<void>((resolve) => {
          const finish = () => { clearTimeout(timer); signal.removeEventListener("abort", finish); resolve(); };
          const timer = setTimeout(finish, 1000);
          signal.addEventListener("abort", finish, { once: true });
        });
      }
    } catch (error) {
      if (!signal.aborted && !(error instanceof SessionEndedError)) console.error("Activity SSE error:", error);
    } finally {
      onDone?.();
    }
  })();
  return () => abortController.abort();
}

// --- Role configs: each role's own settings ---

export interface RoleConfig {
  role: string;
  display_name: string;
  enabled: boolean;
  /** The role prompt: what this kind of agent is responsible for. */
  system_prompt: string;
  /** The system-recommended prompt; "Reset to recommended" copies it into system_prompt. */
  default_prompt: string;
  max_turns: number;
  timeout_seconds: number;
  extra_args: Record<string, unknown> | null;
  metadata: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
}

/** A source resolved at the record read boundary; historical labels retain their exact wording. */
export interface RecordSource { code: SettingSource | null; label: string | null }
export interface RecordPresentation {
  sources: Record<"harness" | "profile" | "model" | "effort" | "run_budget_usd", RecordSource>;
  system_prompt: { text?: string | null; mode: SystemPromptMode | null; sha256: string | null };
  library: RunLibrary;
}
/** The Agent Profile a run used and where it was selected. */
export interface RunProfile {
  id: string;
  name: string;
  model: string;
  runtime: { id: string; name: string; type: string };
  provider: { id: string; name: string; auth: ProviderAuth };
  source?: string;
}

/** Where each layer of a run's system prompt came from (absent on runs recorded before it existed). */
export interface PromptLayers {
  /** from_role "worker": a Reviewer without a harness of its own at that layer ran with the Worker's. */
  harness?: { source: string; sha256: string; project_id?: string; from_role?: "worker" } | null;
  role?: { config_id: string; sha256: string; recommended: boolean };
  project?: { id: string; background_sha256: string | null; updated_at: string | null } | null;
  task?: { kind: "plan" | "work" | "review"; task_id: string | null; step_id: string | null; sha256: string } | null;
  contract?: { name: string; sha256: string };
  /** A run as a role its task's Planner defined: that role, at the version the run started with. */
  task_role?: RunRole;
  /** The flag set that kept the operator's personal Claude Code configuration out of the run. */
  isolation?: string;
}

/** One of the repository's instruction files a run's runtime was given: read by the runtime itself, or put in its
 * system prompt by Looper (the text's sha256, the file's size and the bytes clipped; or why it could not be read). */
export interface ProjectInstructionFile {
  /** From the run's working directory. */
  path: string;
  delivery: "native" | "injected";
  sha256?: string;
  bytes?: number;
  clipped_bytes?: number;
  error?: string;
}

/** quota: wait for the reset; transient: try again later; environment: someone must fix it; judgment: the rest. */
export type FailureClass = "quota" | "transient" | "environment" | "judgment";

export interface LlmRecord {
  mode_selection?: RunModeSelection | null;
  id: number;
  agent_id: string;
  task_id: string | null;
  session_id: string | null;
  /** `interrupted`: Looper stopped the run before it ended (a kill, its task or the server stopping), or the server
   * running it died. */
  status: "running" | "completed" | "failed" | "interrupted";
  input_summary: string | null;
  output_summary: string | null;
  input_text: string | null;
  output_text: string | null;
  /** The run's own tokens; for a resident agent's turn, that turn's share of its session. */
  input_tokens: number | null;
  output_tokens: number | null;
  /** Prompt tokens read from the cache and written to it. */
  cache_read_tokens?: number | null;
  cache_creation_tokens?: number | null;
  /** The run's own cost; for a resident agent's turn, that turn's share of its session. */
  cost_usd: number | null;
  /** Who priced the run: the runtime reported it, or Looper from the provider's prices; null when unpriced. */
  cost_source?: "runtime" | "provider_price" | null;
  /** The context at the run's end: the prompt of its last main-loop model request. */
  context_tokens?: number | null;
  /** The context compactions during the run; null for runs recorded before they were. */
  compactions?: Compaction[] | null;
  duration_ms: number | null;
  model: string | null;
  error: string | null;
  /** Why a failed run failed, recorded while failure typing (`engine.failure_typing`) is on; null otherwise. */
  failure_class?: FailureClass | null;
  failure_cause?: string | null;
  metadata: {
    /** Beside the failure class: whether a typed field or the runtime's error text told it, and when a used-up
     * window resets. */
    failure?: { signal: "typed" | "text"; resets_at?: string };
    llmrec?: { state: string; reason?: string; detail?: string; route_id?: string };
    ttadk_check?: string;
    command?: string[];
    cwd?: string;
    /** The task step a Worker or Reviewer ran. */
    step_id?: string;
    /** The system prompt Looper supplied to the runtime. */
    system_prompt?: string;
    system_prompt_sha256?: string;
    /** Raw evidence of the selected prompt mode, when recorded. */
    system_prompt_mode?: SystemPromptMode;
    prompt_layers?: PromptLayers;
    /** The Agent Profile the run used and where it was selected (`runProfile` reads it for every run). */
    profile?: RunProfile;
    /** The model asked for (an alias or full name) and where it came from. */
    model_choice?: { model: string; source?: string; effort: string | null };
    /** The environment variables from the agent settings: their names, with each value's sha256. */
    env?: { sha256: string; keys: Record<string, string> };
    /** The repository's own CLAUDE.md and AGENTS.md the runtime was given (runs recorded before it lack it). */
    project_instructions?: ProjectInstructionFile[];
    /** Catalog entries this runtime left unloaded. Absent, or `skipped` empty, when it loaded them or had none. */
    runtime_catalog?: {
      runtime?: string;
      skipped?: (string | { name?: string; reason?: string; item?: string; path?: string })[];
      skills_as_documents?: string[];
      skill_dirs?: string[];
    };
    presentation?: RecordPresentation;
    accounting_basis?: "subscription_equivalent";
    /** Not a Claude run: the user sent /new and the Manager dropped this session (sender: Lark open_id or
     * Telegram user id; none from the web chat). */
    session_reset?: { channel: string; sender: string | null; chat: string | null; previous_session_id: string | null };
  } | null;
  created_at: string;
  finished_at: string | null;
  /** Heartbeat: last time the run produced any output. */
  last_output_at: string | null;
  /** A Worker or Reviewer run as a role its task's Planner defined; absent for a built-in role's run. */
  task_role?: RunRole;
}

/** List rows omit full bodies, metadata.system_prompt, presentation prompt text and metadata.command. */
export type LlmRecordSummary = Omit<LlmRecord, "input_text" | "output_text"> & {
  input_chars: number;
  output_chars: number;
};

/** The canonical Agent Profile supplied by the record read boundary. */
export function runProfile(record: Pick<LlmRecord, "metadata">): RunProfile | null {
  return record.metadata?.profile ?? null;
}

/** One context compaction (Claude Code's compact_boundary): automatic or /compact, with its context before and after. */
export interface Compaction {
  trigger?: "auto" | "manual" | string;
  pre_tokens?: number;
  post_tokens?: number;
  duration_ms?: number;
}

/** One of an agent's turns, for its context over time. */
export interface AgentTurn {
  id: number;
  created_at: string;
  status: LlmRecord["status"];
  session_id: string | null;
  cost_usd: number | null;
  context_tokens: number | null;
  compactions: Compaction[] | null;
}

/** An agent's spending in total, by session and by UTC day, and its latest turns oldest first. */
export interface AgentUsage {
  agent_id: string;
  total: { cost_usd: number; runs: number; running: number; unpriced_runs: number; compactions: number };
  by_session: { session_id: string | null; cost_usd: number; runs: number; first_at: string; last_at: string }[];
  by_day: { day: string; cost_usd: number; runs: number }[];
  turns: AgentTurn[];
  latest_context_tokens: number | null;
}

export async function fetchAgentUsage(agentId: string, turns = 100, signal?: AbortSignal): Promise<AgentUsage> {
  const result = await callV1<AgentUsage>("/api/v1/runs/usage", { agent_id: agentId, turns }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** One stream-json event of a run, in order. */
export interface LlmRecordEvent {
  seq: number;
  event: Record<string, unknown>;
  created_at: string;
}

export async function fetchRoleConfigs(): Promise<RoleConfig[]> {
  const result = await callV1<{ configs: RoleConfig[] }>("/api/v1/roles/list", {});
  if ("status" in result) throw new V1Error(202, "unavailable", "Roles unexpectedly need confirmation.");
  return result.configs;
}

export async function updateRoleConfig(role: string, fields: Partial<RoleConfig>): Promise<RoleConfig> {
  const result = await callV1<RoleConfig>("/api/v1/roles/update", { role, fields });
  if ("status" in result) throw new V1Error(202, "unavailable", "Role update needs explicit confirmation.");
  return result;
}

/** Reset a role's prompt to the system-recommended default. */
export async function resetRolePrompt(role: string): Promise<RoleConfig> {
  const result = await callV1<RoleConfig>("/api/v1/roles/reset_prompt", { role });
  if ("status" in result) throw new V1Error(202, "unavailable", "Role reset needs explicit confirmation.");
  return result;
}

export async function fetchLlmRecords(params: {
  agent_id?: string;
  task_id?: string;
  /** A role: "manager", "planner" (each task's Planner), "worker" or "reviewer". */
  role?: string;
  limit?: number;
  offset?: number;
  outside_mode?: boolean;
}): Promise<LlmRecordSummary[]> {
  const result = await callV1<{ records: LlmRecordSummary[] }>("/api/v1/runs/list", params);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.records;
}

export async function fetchLlmRecord(recordId: number): Promise<LlmRecord> {
  const result = await callV1<{ record: LlmRecord }>("/api/v1/runs/get", { record_id: recordId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.record;
}

/** Events with seq greater than `after`, so a viewer can follow a running agent. */
export async function fetchLlmRecordEvents(recordId: number, after = 0): Promise<LlmRecordEvent[]> {
  const result = await callV1<{ events: LlmRecordEvent[] }>("/api/v1/runs/events", { record_id: recordId, after });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.events;
}

export interface LlmrecSettings {
  enabled: boolean;
  include_oauth: boolean;
  retention_days: LlmrecLimit;
  max_total_mb: LlmrecLimit;
  stored_bytes: number;
  request_count: number;
  proxy: {
    state: "running" | "stopped" | "unavailable" | "outdated";
    port: number | null;
    pid: number | null;
    requests: number;
    recorded: number;
    gaps: number;
    gap_reasons: Record<string, number>;
    dropped: number;
    skipped: number;
    write_errors: number;
  };
}

export interface LlmrecLimit {
  value: number;
  source: "setting" | "built-in";
  built_in: number;
  minimum: number;
  maximum: number;
}

export interface GatewayUsage {
  requests?: number;
  input_tokens?: number;
  cache_read_input_tokens?: number;
  cache_creation_input_tokens?: number;
  output_tokens?: number;
  errors_by_type?: Record<string, number>;
  usage_missing?: number;
  cache_fields_missing?: number;
  tool_args_invalid?: number;
  stream_errors?: number;
  pings?: number;
  dropped?: Record<string, number>;
  degraded?: Record<string, number>;
  clamped?: Record<string, number>;
}

export interface GatewaySettings {
  enabled: boolean;
  port: number | null;
  url: string | null;
  key_exists: boolean;
  aliases: { alias: string; model_id: string; model_name: string; provider_id: string; provider_name: string; enabled: boolean }[];
  client_environment: Record<string, string>;
  proxy: LlmrecSettings["proxy"];
  translate: GatewayUsage;
  auth_failures: number;
  alias_usage: Record<string, GatewayUsage>;
}

async function gatewayOperation<T extends object>(operation: string, fields: object = {}): Promise<T> {
  const result = await callV1<T>(`/api/v1/gateway/${operation}`, fields);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export const fetchGatewaySettings = () => gatewayOperation<GatewaySettings>("get");
export const updateGatewaySettings = (fields: { enabled: boolean; port?: number }) => gatewayOperation<GatewaySettings>("update", fields);
export const setGatewayAlias = (alias: string, model_id: string) => gatewayOperation<GatewaySettings>("alias_set", { alias, model_id });
export const deleteGatewayAlias = (alias: string) => gatewayOperation<GatewaySettings>("alias_delete", { alias });
export const revealGatewayKey = () => gatewayOperation<{ key: string }>("key_reveal");
export const rotateGatewayKey = () => gatewayOperation<{ key: string }>("key_rotate");

export interface MessageStreamRun {
  run_id: number;
  mode: string;
  trigger: string;
  status: string;
  started_at: string;
  finished_at: string | null;
  events_new: number;
  events_seen: number;
  events_skipped: number;
  skipped_by_deletion: number;
  files_rescanned: number | null;
  error: string | null;
}

export interface MessageStreamSource {
  source_id: string;
  name: string;
  kind: string;
  ingest_mode: "off" | "bridge" | "collect";
  bridge_dir: string;
  start_from: "end" | "beginning";
  cron: string;
  timezone: string;
  user_open_id: string | null;
  health: "off" | "healthy" | "degraded" | "stale";
  last_run_at: string | null;
  last_ok_at: string | null;
  committed_seq: number;
  events: number;
  events_last_hour: number;
  newest_sent_at: string | null;
  body_bytes: number;
  chats: number;
  chats_excluded: number;
  chats_failing: number;
  last_run: MessageStreamRun | null;
  body_retention_days: number | null;
  app_body_retention_days: number | null;
  retention_last_at: string | null;
  events_last_day: number;
  body_bytes_last_day: number;
  bodies_dropped: number;
}

export interface MessageStreamConfiguration {
  source_id?: string;
  ingest_mode?: "off" | "bridge";
  bridge_dir?: string;
  start_from?: "end" | "beginning";
  user_open_id?: string | null;
}

async function messageStreamOperation<T extends object>(operation: string, fields: object = {}, signal?: AbortSignal, session?: string): Promise<T> {
  const result = await callV1<T>(`/api/v1/message_stream/${operation}`, fields, { signal, session });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export const fetchMessageStream = (signal?: AbortSignal) =>
  messageStreamOperation<{ sources: MessageStreamSource[] }>("status", {}, signal);
export const fetchMessageStreamRuns = (source_id: string, signal?: AbortSignal) =>
  messageStreamOperation<{ source_id: string; runs: MessageStreamRun[] }>("runs", { source_id, limit: 20 }, signal);
export const configureMessageStream = (fields: MessageStreamConfiguration) =>
  messageStreamOperation<MessageStreamSource>("configure", fields);

export interface MessageStreamChat {
  chat_id: string;
  kind: string;
  name: string;
  inclusion: "included" | "excluded";
  state: string;
  events_7d: number;
  purged_at: string | null;
}

export interface MessageStreamDeletion {
  source_id: string;
  scope: "message" | "range" | "chat";
  message_id?: string;
  chat_id?: string;
  start?: string;
  end?: string;
}

export interface MessageStreamDeletionPreview {
  /** Client-only action session: confirmation must use the same session as this preview. */
  session: string;
  source_id: string;
  scope: MessageStreamDeletion["scope"];
  events: number;
  confirmation_token: string;
  backups: { count: number; earliest_at: string | null };
  limits: string[];
}

export const fetchMessageStreamChats = (source_id: string, search = "", signal?: AbortSignal) =>
  messageStreamOperation<{ source_id: string; chats: MessageStreamChat[] }>("chats", { source_id, search }, signal);
export const setMessageStreamChat = (source_id: string, chat_id: string, included: boolean) =>
  messageStreamOperation<MessageStreamChat>("chat_update", { source_id, chat_id, included });
export const previewMessageStreamDeletion = async (fields: MessageStreamDeletion): Promise<MessageStreamDeletionPreview> => {
  const session = randomId();
  const preview = await messageStreamOperation<Omit<MessageStreamDeletionPreview, "session">>("delete_preview", fields, undefined, session);
  return { ...preview, session };
};
export const deleteMessageStream = (fields: MessageStreamDeletion & { confirmation_token: string }, session: string) =>
  messageStreamOperation<{ source_id: string; deleted: number; deletion_id: number }>("delete", fields, undefined, session);

export interface TriageWhy {
  case: "triage_off" | "out_of_scope" | "not_yet" | "skipped" | "event" | "uncited" | "unknown";
  cause?: "disabled" | "no_subscription";
  rule?: "chat_excluded" | "imported_history" | "own_app" | "sender_kind";
  next_run_at?: string | null;
  cursor_seq?: number;
  skip_reason?: string;
  run_id?: string;
  event_id?: string;
  category?: "important" | "digest" | "ignore";
  reason?: string;
  reason_kind?: "model" | "uncited" | "raised";
  handling?: string;
  checked?: string[];
}

export async function triageWhy(message: string): Promise<TriageWhy> {
  const result = await callV1<TriageWhy>("/api/v1/triage/why", { message });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface LlmrecSettingsUpdate {
  enabled?: boolean;
  include_oauth?: boolean;
  retention_days?: number | null;
  max_total_mb?: number | null;
}

export async function fetchLlmrecSettings(): Promise<LlmrecSettings> {
  const result = await callV1<LlmrecSettings>("/api/v1/llmrec_settings/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateLlmrecSettings(fields: LlmrecSettingsUpdate): Promise<LlmrecSettings> {
  const result = await callV1<LlmrecSettings>("/api/v1/llmrec_settings/update", fields);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface LlmRequestsPurgeResult { requests: number; routes: number }

export async function purgeLlmRequests(): Promise<LlmRequestsPurgeResult> {
  const result = await callV1<LlmRequestsPurgeResult>("/api/v1/llm_requests/purge", { all: true });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result;
}

export interface LlmRequestTranslation {
  api: "openai-chat";
  dialect: string;
  upstream_model: string | null;
  upstream_path: string;
  upstream_status: number | null;
  upstream_request_id: string | null;
  finish_reason: string | null;
  upstream_usage: Record<string, unknown> | null;
  upstream_request_bytes: number | null;
  upstream_request_sha256: string | null;
  common_prefix_bytes: number | null;
  // Absent on recordings made before prompt-based prefix reuse was introduced.
  common_prefix_tokens?: number | null;
  previous_prompt_tokens?: number | null;
  notes: Record<string, Record<string, number>>;
  usage_missing: boolean;
}

export interface LlmRequestRow {
  id: number;
  route_id: string;
  proxy_instance: string;
  proxy_seq: number;
  record_id: number | null;
  after_record_id: number | null;
  agent_id: string;
  task_id: string | null;
  started_at: string;
  method: string;
  path: string;
  kind: "model" | "count_tokens" | "other";
  model: string | null;
  stream: boolean | null;
  status: number | null;
  outcome: "completed" | "upstream_error" | "client_closed" | "proxy_error";
  error: string | null;
  ttfb_ms: number | null;
  duration_ms: number | null;
  request_headers: Record<string, string>;
  response_headers: Record<string, string> | null;
  request_bytes: number;
  response_bytes: number | null;
  request_sha256: string;
  input_tokens: number | null;
  cache_read_tokens: number | null;
  cache_write_tokens: number | null;
  output_tokens: number | null;
  usage: Record<string, unknown> | null;
  record_gap: string | null;
  body_sanitized: boolean;
  translation?: LlmRequestTranslation | null;
}

export interface LlmRequest extends LlmRequestRow {
  request_body: unknown;
  response_body: unknown;
  response_raw: string | null;
  new_from_index: number | null;
  route: { id: string; agent_id: string; task_id: string | null; step_id: string | null;
    role: string | null; runtime_type: string; provider_id: string | null; protocol: string | null; model: string | null;
    upstream_host: string; upstream_path: string };
}

export interface LlmRequestFilter {
  task_id?: string;
  agent_id?: string;
  record_id?: number;
  since?: string;
  until?: string;
}

export async function fetchLlmRequests(params: LlmRequestFilter & {
  route_id?: string; between_turns?: boolean; before_id?: number; limit?: number;
}, signal?: AbortSignal): Promise<LlmRequestRow[]> {
  const result = await callV1<{ requests: LlmRequestRow[] }>("/api/v1/llm_requests/list", params, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.requests;
}

export async function fetchLlmRequest(id: number, signal?: AbortSignal): Promise<LlmRequest> {
  const result = await callV1<{ request: LlmRequest }>("/api/v1/llm_requests/get", { request_id: id }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.request;
}

/** Complete stored content, including explicit gaps; cancellation never downloads a partial file. */
export async function exportLlmRequests(filter: LlmRequestFilter, options: {
  signal?: AbortSignal; onProgress?: (count: number) => void;
} = {}): Promise<number> {
  const chunks: BlobPart[] = [JSON.stringify({ type: "llmrec_export", format: 1,
    exported_at: new Date().toISOString(), filter,
    redaction: "header values outside the allowlist are never stored; bodies are complete unless record_gap says otherwise" }) + "\n"];
  const maxBytes = 256 * 1024 * 1024;
  let bytes = new Blob(chunks).size;
  let after: number | undefined, count = 0;
  do {
    options.signal?.throwIfAborted();
    const page = await callV1<{ requests: LlmRequest[]; next_after_id: number | null }>(
      "/api/v1/llm_requests/export", { ...filter, ...(after === undefined ? {} : { after_id: after }), limit: 50 },
      { signal: options.signal });
    if ("status" in page) throw new V1Error(202, "unavailable", page.impact);
    options.signal?.throwIfAborted();
    const chunk = new Blob(page.requests.map((request) => JSON.stringify(request) + "\n"));
    bytes += chunk.size;
    if (bytes > maxBytes)
      throw new Error("Dashboard exports are limited to 256 MiB. Use loopercli llm-requests export for larger exports.");
    chunks.push(chunk);
    count += page.requests.length;
    options.onProgress?.(count);
    if (page.next_after_id !== null && (page.next_after_id <= (after ?? 0) || !page.requests.length))
      throw new Error("The export cursor did not advance.");
    after = page.next_after_id ?? undefined;
  } while (after !== undefined);
  options.signal?.throwIfAborted();
  const scope = filter.record_id !== undefined ? "record" : filter.agent_id ? "agent" : filter.task_id ? "task" : "since";
  const id = String(filter.record_id ?? filter.agent_id ?? filter.task_id ?? filter.since).replace(/[^\w.-]/g, "_");
  const url = URL.createObjectURL(new Blob(chunks, { type: "application/x-ndjson" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = `llm-requests-${scope}-${id}.jsonl`;
  document.body.appendChild(link);
  try { link.click(); } finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  return count;
}

// --- The registry: runtimes, LLM providers and the Agent Profiles made of them ---

/** What a runtime of one type can do; `capabilities` decide which roles its Agent Profiles can run. */
export interface RuntimeType {
  type: string;
  in_process: boolean;
  /** Package probe diagnosis when an in-process type has no registered runtime yet. */
  probe_error?: string | null;
  label: string;
  /** The command a runtime of this type runs when its executable is empty. */
  default_executable: string;
  /** The id its built-in runtime has once found on the server's PATH: rt-<type>. */
  runtime_id: string;
  protocols: string[];
  translated_protocols: string[];
  capabilities: string[];
  /** The roles its capabilities let it run. */
  roles: AgentRole[];
  auth_kinds: ProviderAuth[];
  /** Exact accepted model ids, or null when the provider's catalog is unrestricted by the runtime. */
  supported_models: string[] | null;
  /** Accepted effort levels, or null when the runtime uses the registry-wide choices. */
  effort_levels?: string[] | null;
  can_replace_system_prompt: boolean;
  /** Whether a run with no tool replaces the system prompt although a run with tools appends to it. */
  replaces_prompt_without_tools: boolean;
  loads_operator_config: boolean;
  replace_system_prompt_refusal: string | null;
  /** Whether its Manager or Planner session can interrupt a reply (a user's stop is offered). */
  can_interrupt: boolean;
}

/** A runtime on this machine: built in (one per type found on the server's PATH), or one registered by hand
 * before runtimes were built in (`builtin` false), kept read-only while an Agent Profile uses it. */
export interface Runtime {
  runtime_id: string;
  launcher?: "native" | "ttadk";
  /** Provider authentication accepted by this runtime's launcher, computed by the server. */
  auth_kinds: ProviderAuth[];
  in_process: boolean;
  name: string;
  type: string;
  type_label: string;
  /** "" = the type's default (for the built-in Claude Code runtime, the server's claude). */
  executable: string;
  default_executable: string | null;
  /** Where the executable is on the server's PATH; null when it is not found. */
  path: string | null;
  protocols: string[];
  /** What `<executable> --version` printed at the last probe; null when not probed or it failed. */
  version: string | null;
  capabilities: string[];
  /** The roles its capabilities let it run. */
  roles: AgentRole[];
  probed_at: string | null;
  probe_error: string | null;
  builtin: boolean;
  profile_count: number;
}

/** "oauth": the runtime's own login; "api_key": a key stored in Looper. */
export type ProviderAuth = "oauth" | "api_key";

/** Prices are USD per million tokens. */
export type PriceField = "input_usd_per_mtok" | "output_usd_per_mtok" | "cache_read_usd_per_mtok" | "cache_write_usd_per_mtok";

/** An environment variable a provider adds to the runs that use it. */
export interface ProviderEnvEntry {
  key: string;
  value: string;
}

/** A runtime's own login as the server last read it: "chatgpt" (Codex's ChatGPT login, what its login provider
 * runs with), "logged_in" (Grok's login file is there), "other_method", "not_logged_in", "unknown", or
 * "unavailable" while a forked login a run found is not cleared; "checking" while the first probe is pending. */
export interface ProviderLogin {
  state: "chatgpt" | "logged_in" | "other_method" | "not_logged_in" | "checking" | "unknown" | "unavailable";
  detail: string;
  refreshing?: boolean;
}

/** How a profile's runs are priced: by its runtime, or by Looper at the provider's prices; which models lack a
 * price. */
export interface ProfileCostBasis {
  source: "runtime" | "provider_price" | null;
  /** The figure is what a subscription's usage would cost at API prices, not money spent. */
  equivalent: boolean;
  /** Models its runs use without a full price: those runs record tokens only and no spend cap applies. */
  unpriced: string[];
}

/** Where a profile is selected: the settings layers (a project's with its name), how many tasks chose it, and the
 * projects whose Planners may choose it. */
export interface ProfileUsedBy {
  layers: { scope: SettingLayer; role: AgentRole | null; project_id: string | null; project_name: string | null }[];
  task_count: number;
  schedule_count: number;
  /** The names of the projects whose list of profiles the Planner may choose holds it. */
  allowed_in: string[];
  /** The Manager's current session runs on it. */
  manager_session?: boolean;
  /** Operator workflows that select this profile, including their custom roles. */
  workflows?: string[];
}

export type SystemPromptMode = "append" | "replace";

export interface RegistryLimits {
  name_max_chars: number;
  models_max: number;
  model_fields: string[];
  price_fields: PriceField[];
  protocols: string[];
  api_formats: ApiFormat[];
  auth_kinds: ProviderAuth[];
  effort_levels: string[];
  /** The runtime capabilities each role needs. */
  role_capabilities: Record<AgentRole, string[]>;
  /** What a stored secret reads as; sent back, it keeps the secret. */
  secret_mask: string;
  /** Variables a provider's env cannot set: the runtimes' bindings set them. */
  provider_env_owned: string[];
}

export type ApiFamily = "anthropic" | "openai";
export interface ApiFormat {
  family: ApiFamily;
  label: string;
  protocols: { protocol: ApiProtocol; label: string }[];
}

export type ApiProtocol = "anthropic-messages" | "openai-chat" | "openai-responses";
export type VendorKind = "glm-bigmodel" | "glm-zai" | "deepseek" | "kimi-moonshot-cn" | "kimi-moonshot"
  | "cpa" | "opencode" | "sub2api" | "claude-subscription" | "codex-login" | "coco-login" | "grok-login" | "cursor-login" | "agy-login" | "custom";

export interface ProviderEndpoint {
  provider_id?: string;
  protocol: ApiProtocol;
  base_url: string;
  /** Only migrated endpoints may retain the runtime's default URL. */
  use_runtime_default: boolean;
}

/** An account owns endpoints and credentials; callable models and prices live separately. */
export interface Provider {
  provider_id: string;
  name: string;
  vendor_type: VendorKind;
  auth: ProviderAuth;
  oauth_runtime_type: string | null;
  endpoints: ProviderEndpoint[];
  suggested_models: string[];
  login: ProviderLogin | null;
  env: ProviderEnvEntry[];
  max_concurrency: number | null;
  api_key: string | null;
  builtin: boolean;
  enabled: boolean;
  endpoint_count: number;
  model_count: number;
  profile_count: number;
  created_at: string;
  updated_at: string;
}

export type ChatDialect = "generic" | "openai" | "deepseek" | "moonshot" | "zhipu" | "qwen" | "vllm" | "minimax" | "ark" | "openrouter";

export interface Model {
  model_id: string;
  provider_id: string;
  provider_name: string;
  provider_enabled: boolean;
  name: string;
  protocol: ApiProtocol;
  chat_dialect: ChatDialect | null;
  effective_chat_dialect: ChatDialect | null;
  context_window: number | null;
  input_usd_per_mtok: number | null;
  output_usd_per_mtok: number | null;
  cache_read_usd_per_mtok: number | null;
  cache_write_usd_per_mtok: number | null;
  efforts: string[] | null;
  background_model: string | null;
  catalog_order: number;
  builtin: boolean;
  profile_count: number;
  endpoint: ProviderEndpoint;
  prices: Record<PriceField, { override: number | null; effective: number | null; source: "override" | "builtin" | "unknown" }>;
  warnings: string[];
  created_at: string;
  updated_at: string;
}

/** Creation defaults only; selecting a vendor never registers its suggested models. */
export interface VendorType {
  vendor_type: VendorKind;
  auth: ProviderAuth;
  oauth_runtime_type: string | null;
  endpoints: ProviderEndpoint[];
  suggested_models: (Partial<Pick<Model, "context_window" | "background_model" | "efforts" | PriceField>>
    & Pick<Model, "name" | "protocol">)[];
  env: ProviderEnvEntry[];
  requires_url_confirmation: boolean;
}

export interface ProfileDshPluginView {
  id: string;
  name: string;
  version: string;
  fingerprint: string;
  config_sha256: string;
}

export interface ProfileDshPluginInput {
  id: string;
  name: string;
  version: string;
  fingerprint: string;
  config?: Record<string, unknown>;
}

export interface ProfileEngineOptionsView {
  dsh_plugins: ProfileDshPluginView[];
  unreadable?: string;
}

export interface ProfileEngineOptionsInput {
  dsh_plugins?: ProfileDshPluginInput[];
}

export interface AgentProfile {
  fallback_profile_id?: string | null;
  profile_id: string;
  name: string;
  model_id: string;
  model_path: "direct" | "translated";
  model: Pick<Model, "model_id" | "name" | "protocol" | "provider_id">;
  effort: string | null;
  agent_teams: boolean;
  web_search: boolean;
  custom_prompt: string;
  engine_options?: ProfileEngineOptionsView;
  runtime_id: string;
  runtime_name: string;
  runtime_type: string;
  provider: Pick<Provider, "provider_id" | "name" | "vendor_type" | "auth" | "enabled">;
  builtin: boolean;
  roles: AgentRole[];
  used_by: ProfileUsedBy;
  cost: ProfileCostBasis;
  warnings: string[];
}

export interface Registry {
  runtime_types: RuntimeType[];
  runtimes: Runtime[];
  providers: Provider[];
  models: Model[];
  profiles: AgentProfile[];
  vendor_types: VendorType[];
  prices: { as_of: string; sources: string[]; models: Record<string, Record<PriceField, number | null>> };
  limits: RegistryLimits;
}

export interface ProviderFields {
  name?: string;
  vendor_type?: VendorKind;
  endpoints?: ProviderEndpoint[];
  env?: ProviderEnvEntry[];
  max_concurrency?: number | string | null;
  /** Omitted or masked keeps the key; null removes it. */
  api_key?: string | null;
}

export type CreateProviderFields = ProviderFields & Pick<Provider, "name" | "vendor_type">;

export interface ProfileFields {
  fallback_profile_id?: string | null;
  name?: string;
  runtime_id?: string;
  model_id?: string;
  effort?: string | null;
  agent_teams?: boolean;
  web_search?: boolean;
  custom_prompt?: string;
  engine_options?: ProfileEngineOptionsInput;
}

/** Mutable model settings. Empty numeric inputs clear overrides; invalid text is validated by the server. */
export type ModelFields = Partial<Record<PriceField | "context_window", number | string | null>> & {
  efforts?: string[] | null;
  background_model?: string | null;
  chat_dialect?: ChatDialect | null;
};

/** A model's account, exact name and protocol are immutable after creation. */
export type CreateModelFields = ModelFields & Pick<Model, "provider_id" | "name" | "protocol">;

export interface ListedModel {
  name: string;
  context_window: number | null;
  registered: ApiProtocol[];
  builtin_price: boolean;
  addable: boolean;
  problem: string | null;
}

export interface ModelListing {
  family: ApiFamily;
  base_url: string;
  protocols: ApiProtocol[];
  state: "listed" | "failed" | "skipped";
  problem: string | null;
  truncated: boolean;
  models: ListedModel[];
}

export function protocolLabel(registry: Registry, protocol: ApiProtocol): string {
  return registry.limits.api_formats.flatMap((format) => format.protocols)
    .find((item) => item.protocol === protocol)?.label ?? protocol;
}

export interface PromptBlock {
  name: string;
  owner: "looper" | "runtime";
  text: string | null;
  note: string;
}

export interface PromptPreview {
  profile: { id: string; name: string };
  role: AgentRole;
  runtime: string;
  /** What the launch uses: the role's mode on Claude Code, append elsewhere. */
  system_prompt_mode: SystemPromptMode;
  role_system_prompt_mode: SystemPromptMode;
  custom_prompt_set: boolean;
  looper_prompt_sha256: string;
  prompt_layers: Record<string, unknown>;
  blocks: PromptBlock[];
  notes: string[];
}

/** Window event fired after this dashboard changes the registry, so profile selectors reload at once. */
export const REGISTRY_CHANGED_EVENT = "looper:registry-changed";

export async function fetchRegistry(): Promise<Registry> {
  const result = await callV1<Registry>("/api/v1/registry/view", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Re-detect: run `<executable> --version` again and record its version or error; for a type's built-in runtime
 * not found yet (rt-<type>), look for it on the server's PATH again (404 when it is not there). */
export async function probeRuntime(runtimeId: string): Promise<{ runtime: Runtime }> {
  const result = await callV1<{ runtime: Runtime }>("/api/v1/runtimes/probe", { runtime_id: runtimeId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

export async function createProvider(fields: CreateProviderFields): Promise<{ provider: Provider; warnings: string[] }> {
  const result = await callV1<{ provider: Provider; warnings: string[] }>("/api/v1/provider_accounts/create", fields);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

export async function fetchProviderModels(providerId: string): Promise<{ provider_id: string; listings: ModelListing[] }> {
  const result = await callV1<{ provider_id: string; listings: ModelListing[] }>("/api/v1/provider_accounts/fetch_models",
    { provider_id: providerId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function addModels(providerId: string, models: Omit<CreateModelFields, "provider_id">[]): Promise<{
  models: Model[]; skipped: { name: string; protocol: ApiProtocol; reason: string }[]; warnings: string[];
}> {
  const result = await callV1<{ models: Model[]; skipped: { name: string; protocol: ApiProtocol; reason: string }[]; warnings: string[] }>(
    "/api/v1/models/add_many", { provider_id: providerId, models: models.map(modelSettings) });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  if (result.models.length) window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

export async function updateProvider(
  providerId: string,
  fields: ProviderFields,
): Promise<{ provider: Provider; warnings: string[] }> {
  const result = await callV1<{ provider: Provider; warnings: string[] }>("/api/v1/provider_accounts/update",
    { provider_id: providerId, fields });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new CustomEvent(REGISTRY_CHANGED_EVENT, { detail: { provider: result.provider } }));
  return result;
}

export async function setProviderEnabled(
  providerId: string,
  enabled: boolean,
): Promise<{ provider: Provider; warnings: string[] }> {
  const result = await callV1<{ provider: Provider; warnings: string[] }>("/api/v1/provider_accounts/set_enabled",
    { provider_id: providerId, enabled });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

export async function deleteProvider(providerId: string): Promise<{ deleted: string }> {
  const result = await callV1<{ deleted: string }>("/api/v1/provider_accounts/delete", { provider_id: providerId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

function modelSettings(fields: ModelFields): ModelFields {
  const settings = { ...fields };
  for (const key of ["context_window", "input_usd_per_mtok", "output_usd_per_mtok",
    "cache_read_usd_per_mtok", "cache_write_usd_per_mtok"] as const) {
    const value = settings[key];
    if (typeof value === "string" && value.trim() !== "" && Number.isFinite(Number(value))) {
      settings[key] = Number(value);
    }
  }
  return settings;
}

export async function createModel(fields: CreateModelFields): Promise<{ model: Model; warnings: string[] }> {
  const { provider_id, ...settings } = fields;
  const result = await callV1<{ model: Model; warnings: string[] }>("/api/v1/ops/models/create",
    { provider: provider_id, ...modelSettings(settings) });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

export async function updateModel(modelId: string, fields: ModelFields): Promise<{ model: Model; warnings: string[] }> {
  const result = await callV1<{ model: Model; warnings: string[] }>("/api/v1/ops/models/update",
    { model: modelId, ...modelSettings(fields) });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

export async function deleteModel(modelId: string): Promise<{ deleted: string }> {
  const result = await callV1<{ deleted: string }>("/api/v1/ops/models/delete", { model: modelId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

/** After checking a runtime's own login on the machine (Codex's, Grok's): let runs use it again after a run found it
 * forked. */
export async function clearLoginProblem(providerId: string): Promise<{ provider: Provider; warnings?: string[] }> {
  const result = await callV1<{ provider: Provider; warnings?: string[] }>("/api/v1/provider_accounts/clear_login_problem",
    { provider_id: providerId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

/** Register an Agent Profile; refused (400) when its runtime cannot use the selected model and its derived account. */
export async function createAgentProfile(fields: ProfileFields): Promise<{ profile: AgentProfile; warnings: string[] }> {
  const result = await callV1<{ profile: AgentProfile; warnings: string[] }>("/api/v1/profiles/create", fields);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

export async function updateAgentProfile(
  profileId: string,
  fields: ProfileFields,
): Promise<{ profile: AgentProfile; warnings: string[]; task_manager_warnings?: SettingWarning[] }> {
  const result = await callV1<{ profile: AgentProfile; warnings: string[]; task_manager_warnings?: SettingWarning[] }>("/api/v1/profiles/update",
    { profile_id: profileId, fields });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

export async function fetchPromptPreview(profileId: string, role: AgentRole, projectId?: string): Promise<PromptPreview> {
  const result = await callV1<PromptPreview>("/api/v1/profiles/prompt_preview",
    { profile_id: profileId, role, ...(projectId === undefined ? {} : { project_id: projectId }) });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function deleteAgentProfile(profileId: string): Promise<{ deleted: string }> {
  const result = await callV1<{ deleted: string }>("/api/v1/profiles/delete", { profile_id: profileId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  window.dispatchEvent(new Event(REGISTRY_CHANGED_EVENT));
  return result;
}

// --- Agent settings: harness, Agent Profile (with its effort), environment and per-run cap, by layer ---

/** Where a setting comes from, from least to most specific: the built-in default, every role and a role (both in
 * Settings → Roles), a project (all its agents), a role in a project. A later layer wins; the Manager has only the
 * first three. */
export type SettingLayer = "builtin" | "system" | "role" | "project" | "role_project";
/** Where a value came from: a layer, the selected profile itself (its effort), a task's choice of profile, or its
 * Planner's choice of its Workers' or Reviewers' profile, for the rest of the task or for one step. */
export type SettingSource = SettingLayer | "session" | "profile" | "task" | "planner_task" | "planner_step" | "task_role" | "manager" | "ladder_strong";
/** The roles a project's agents have: the Manager spans every project. */
export type ProjectRole = Exclude<AgentRole, "manager">;

/** An environment variable a layer sets; value null unsets a variable an earlier layer set (not in Settings). */
export interface LayerEnvEntry {
  key: string;
  value: string | null;
}

/** One layer's own values; null is not set here (inherits). */
export interface LayerValues {
  harness_prompt: string | null;
  /** An Agent Profile's profile_id. */
  profile_id: string | null;
  env: LayerEnvEntry[];
  /** `--max-budget-usd` on each Claude Code process. */
  run_budget_usd: number | null;
  /** How many of the role run at once in each task that sets none of its own; only the Worker's and the Reviewer's
   * layer in Settings → Roles sets it (null at every other layer). */
  max_concurrency: number | null;
  /** What every run of a role a task's Planner defines ends with; only the system layer sets it (null: the
   * built-in boundaries). */
  boundaries: string | null;
  /** Whether the role replaces Claude Code's default system prompt or appends to it; only a role layer that sets it
   * has one (absent: the role's built-in value, which `effective` shows). */
  system_prompt_mode?: SystemPromptMode | null;
}

export interface Sourced<T> {
  value: T;
  source: SettingSource;
}

/** The Agent Profile that applies, as the layered settings show it. */
export interface EffectiveProfile {
  profile_id: string;
  name: string;
  model: string;
  /** The profile's effort; null = the runtime's default. */
  effort: string | null;
  /** The runtime's and the provider's names. */
  runtime: string;
  provider: string;
}

/** What applies to an agent, and the layer each value came from. */
export interface EffectiveSettings {
  /** from_role "worker": a Reviewer without its own harness at that layer uses the Worker's. */
  harness_prompt: Sourced<string> & { from_role?: "worker" };
  profile: Sourced<EffectiveProfile>;
  /** The profile's own effort: source "profile"; null = the runtime's default (source "builtin"). */
  effort: Sourced<string | null>;
  env: ({ key: string } & Sourced<string>)[];
  /** null = no cap. */
  run_budget_usd: Sourced<number | null>;
  /** The Workers' and Reviewers' default limit per task (source "role" or "builtin"), in Settings → Roles only;
   * absent for the other roles, the system layer and in a project. */
  max_concurrency?: Sourced<number>;
  /** The role's mode (its role layer's, else the built-in one); it applies to every runtime. */
  system_prompt_mode: SystemPromptMode;
}

export interface SettingLimits {
  harness_max_chars: number;
  env_max_entries: number;
  builtin_harness_prompt: string;
  /** The boundaries a run of a role a task's Planner defines ends with when the shared defaults set none. */
  builtin_boundaries: string;
  builtin_model: string;
  /** The Agent Profile every role runs with when no layer selects one. */
  builtin_profile: { profile_id: string; name: string };
  budget_max_usd: number;
  concurrency_max: number;
}

export interface LayerState {
  values: LayerValues;
  effective: EffectiveSettings;
}

/** Settings (the system layer) and each role's layer, with what applies to each role outside any project. */
/** A save of the processor's Agent Profile moved a subscription's next run to another provider (a fact, not a
 * warning): its pending messages, at most `max_events` of the last `max_age_minutes`, go to `provider`. */
export interface ProviderNotice {
  kind: "processor_provider_change";
  provider_id: string;
  provider: string;
  previous_provider: string | null;
  schedule_id: string;
  schedule_name: string;
  project_id: string;
  max_events: number;
  max_age_minutes: number;
}

export interface AgentSettings {
  /** Only a save of the processor's profile carries these, and only when a provider changed. */
  notices?: ProviderNotice[];
  notices_omitted?: number;
  limits: SettingLimits;
  /** `boundaries`: what the runs of roles a task's Planner defines end with, and where it comes from. */
  system: LayerState & { boundaries: { value: string; source: "builtin" | "system" } };
  roles: Record<AgentRole, LayerState>;
  /** Present when a role-layer save would start restricted sessions the chosen runtime cannot run. */
  warnings?: SettingWarning[];
}

/** A project's layer and its roles' layers, with what applies to each role in the project. */
export interface ProjectAgentSettings {
  notices?: ProviderNotice[];
  notices_omitted?: number;
  project_id: string;
  limits: SettingLimits;
  project: { values: LayerValues };
  roles: Record<ProjectRole, LayerState>;
}

/** The fields to change; null (or "") inherits again, `env` replaces the layer's whole list. A number field may be
 * sent as typed, so the server's 400 explains it. */
export type LayerUpdate = { [K in keyof LayerValues]?: LayerValues[K] | string };

export async function fetchAgentSettings(): Promise<AgentSettings> {
  const result = await callV1<AgentSettings>("/api/v1/agent_settings/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", "Agent settings unexpectedly need confirmation.");
  return result;
}

/** The system layer: what every agent inherits (Settings). */
export async function updateSystemSettings(fields: LayerUpdate): Promise<AgentSettings> {
  const result = await callV1<AgentSettings>("/api/v1/agent_settings/update_system", { values: fields });
  if ("status" in result) throw new V1Error(202, "unavailable", "Settings update needs explicit confirmation.");
  return result;
}

/** A role's layer (Settings → Roles). ``role`` is the server's role id, including the task Manager. */
export async function updateRoleSettings(role: string, fields: LayerUpdate): Promise<AgentSettings> {
  const result = await callV1<AgentSettings>("/api/v1/agent_settings/update_role", { role, values: fields });
  if ("status" in result) throw new V1Error(202, "unavailable", "Settings update needs explicit confirmation.");
  return result;
}

export async function fetchProjectAgentSettings(projectId: string): Promise<ProjectAgentSettings> {
  const result = await callV1<ProjectAgentSettings>("/api/v1/project_agent_settings/get", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "unavailable", "Project settings unexpectedly need confirmation.");
  return result;
}

/** A project's layer: all its agents. */
export async function updateProjectLayer(projectId: string, fields: LayerUpdate): Promise<ProjectAgentSettings> {
  const result = await callV1<ProjectAgentSettings>("/api/v1/project_agent_settings/update", { project_id: projectId, values: fields });
  if ("status" in result) throw new V1Error(202, "unavailable", "Project settings update needs explicit confirmation.");
  return result;
}

/** One role's layer in a project. */
export async function updateProjectRoleSettings(
  projectId: string,
  role: ProjectRole,
  fields: LayerUpdate,
): Promise<ProjectAgentSettings> {
  const result = await callV1<ProjectAgentSettings>("/api/v1/project_agent_settings/update_role", { project_id: projectId, role, values: fields });
  if ("status" in result) throw new V1Error(202, "unavailable", "Project settings update needs explicit confirmation.");
  return result;
}

/** An Agent Profile a project's Planners may choose for their task's Workers or Reviewers. */
export interface AllowedProfile {
  profile_id: string;
  name: string;
  /** The runtime's type. */
  runtime: string;
  model: string;
  effort: string | null;
  /** Which of the Worker and the Reviewer it can run. */
  roles: ("worker" | "reviewer")[];
  /** null where the price is unknown. */
  usd_per_million_tokens: { input: number | null; output: number | null };
}

/** The profiles a project's Planners may choose: its list (`profiles`, empty by default, which lets them choose any
 * profile) and what they may choose now (`choosable`: the list, or every profile that can run a Worker or Reviewer). */
export interface AllowedProfiles {
  project_id: string;
  restricted: boolean;
  profiles: AllowedProfile[];
  choosable: AllowedProfile[];
}

export async function fetchAllowedProfiles(projectId: string): Promise<AllowedProfiles> {
  const result = await callV1<AllowedProfiles>("/api/v1/allowed_profiles/get", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "unavailable", "Allowed profiles unexpectedly need confirmation.");
  return result;
}

/** Make `profileIds` the whole list ([] lifts the restriction); a profile it drops takes the Planners' choices of it along.
 * Resolves to the list as saved. */
export async function setAllowedProfiles(projectId: string, profileIds: string[]): Promise<AllowedProfiles> {
  const result = await callV1<AllowedProfiles>("/api/v1/allowed_profiles/replace", { project_id: projectId, profile_ids: profileIds });
  if ("status" in result) throw new V1Error(202, "unavailable", "Allowed profiles update needs explicit confirmation.");
  return result;
}

/** A role a project keeps for its tasks' Planners to copy: checked as a task role is, whether or not the project's
 * Planners define roles. */
export interface RoleTemplate {
  /** Unique in the project; the id a copied role gets unless the Planner gives another. */
  key: string;
  kind: "work" | "review";
  /** One line for the Planner: when the template fits a step. */
  description: string;
  role_prompt: string;
  harness: string | null;
  /** One the project no longer allows (allowed false) is left out of a copy. */
  profile: { profile_id: string; name: string; allowed: boolean } | null;
  /** One no longer installed for roles here is left out of a copy. */
  items: RoleItem[];
  updated_at: string;
}

export interface RoleTemplates {
  project_id: string;
  /** How long a template's role prompt and harness may each be. */
  role_text_max_chars: number;
  templates: RoleTemplate[];
  /** The catalog items installed for roles here, which a role or a template may name. */
  role_items: RoleItem[];
}

export type RoleTemplateFields = Pick<RoleTemplate, "kind" | "description" | "role_prompt" | "harness"> & {
  profile_id: string | null;
  items: string[];
};

/** The roles a project's Planners defined, summed by id across the project's tasks with roles; one id may be
 * another definition in each task. builtin: the built-in Worker's and Reviewer's numbers in the same tasks. */
export interface ProjectRoleStats {
  project_id: string;
  tasks: number;
  roles: { id: string; kinds: ("work" | "review")[]; tasks: number; templates: string[]; stats: RoleStats }[];
  builtin: { worker: RoleStats; reviewer: RoleStats };
}

export async function fetchProjectRoleStats(projectId: string): Promise<ProjectRoleStats> {
  const result = await callV1<ProjectRoleStats>("/api/v1/project_roles/stats", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchRoleTemplates(projectId: string): Promise<RoleTemplates> {
  const result = await callV1<RoleTemplates>("/api/v1/role_templates/list", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Create template `key` or replace it whole; resolves to the project's templates. */
export async function putRoleTemplate(projectId: string, key: string, fields: RoleTemplateFields): Promise<RoleTemplates> {
  const result = await callV1<RoleTemplates>("/api/v1/role_templates/put", { project_id: projectId, key, ...fields });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Delete template `key`; the task roles copied from it keep their versions. */
export async function deleteRoleTemplate(projectId: string, key: string): Promise<RoleTemplates> {
  const result = await callV1<RoleTemplates>("/api/v1/role_templates/delete", { project_id: projectId, key });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

// --- The capability catalog: items acquired into Looper, and where they are installed ---

export type LibraryKind = "plugin" | "skill" | "mcp";
/** How an item was acquired: imported from this machine, uploaded, taken from git, written in Settings ("ui": a skill
 * or an MCP server) or in a project. */
export type ItemOrigin = "machine" | "upload" | "git" | "ui" | "project";
export type AgentRole = "manager" | "planner" | "worker" | "reviewer" | "processor" | "advisor" | "advice_check"
  | "leads_check" | "outbound_check" | "memory_retro" | "chat_router";
/** The roles whose runs have tools: every role but the processor, which runs with none. */
export const TOOL_ROLES: readonly AgentRole[] = ["manager", "planner", "worker", "reviewer"];
/** An install's roles: the built-in ones with tools, and "task_role", the roles a task's Planner defines: such an
 * install loads only for a run of a role that names its item. */
export type InstallRole = Exclude<AgentRole, "processor"> | "task_role";
export const TASK_ROLE: InstallRole = "task_role";
/** An install's role in words: a built-in role's name, or what TASK_ROLE means. */
export const installRoleLabel = (role: InstallRole) => (role === TASK_ROLE ? "roles naming it" : role);
/** The roles a new install names unless the user picks: the built-in ones, never TASK_ROLE. */
export const defaultInstallRoles = (roles: InstallRole[]) => roles.filter((role) => role !== TASK_ROLE);
export type InstallScope = "global" | "project";

/** An item installed on a scope for some roles; a project install never names the manager. */
export interface Install {
  install_id: string;
  item_id: string;
  scope: InstallScope;
  project_id: string | null;
  project_name: string | null;
  roles: InstallRole[];
  /** A disabled install loads nowhere, from the next run on. */
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface CatalogItem {
  item_id: string;
  kind: LibraryKind;
  /** A plugin's name@marketplace, or a skill's name. */
  name: string;
  /** How agents see it: a plugin by its name, a skill as personal:<name> or, written in a project, project:<name>. */
  qualified_name: string;
  origin: ItemOrigin;
  /** The project that wrote it (origin "project"). */
  owner_project_id: string | null;
  owner_project_name: string | null;
  description: string;
  source: string;
  /** A plugin's declared version; "" otherwise. */
  version: string;
  sha256: string;
  size_bytes: number;
  file_count: number;
  /** An uploaded or git item edited here since it came in; re-importing it from git replaces the edit. */
  modified: boolean;
  imported_at: string;
  updated_at: string;
  /** Missing means active. deprecated: a new run skips the skill. Not the install's enabled switch. */
  lifecycle?: "active" | "deprecated";
  /** An MCP server's configuration, its env and header values masked; null for a plugin or a skill. */
  mcp: McpConfig | null;
  /** Global and project installs. */
  installs: Install[];
  /** Explicit Manager installs, including disabled records removed with this item. */
  manager_install_count?: number;
}

export type McpTransport = "stdio" | "http" | "sse";

/** How Claude Code starts (stdio) or reaches (http, sse) an MCP server. In a response every env and header value is
 * the mask; sending the mask back for a name keeps its stored value. */
export interface McpConfig {
  transport: McpTransport;
  command: string;
  args: string[];
  env: Record<string, string>;
  url: string;
  headers: Record<string, string>;
}

export interface McpImport {
  imported_at: string;
  source: string;
  servers: number;
  added: string[];
  updated: string[];
  removed: string[];
  unchanged: number;
  skipped: { item: string; path: string; reason: string }[];
  skipped_count: number;
}

export interface LibrarySkipped {
  item: string;
  /** "" when the whole item was left out. */
  path: string;
  reason: string;
  size_bytes: number | null;
}

export interface LibraryImport {
  imported_at: string;
  source: string;
  plugins: number;
  skills: number;
  added: string[];
  updated: string[];
  removed: string[];
  unchanged: number;
  skipped: LibrarySkipped[];
  skipped_count: number;
}

export interface Catalog {
  items: CatalogItem[];
  /** Items installed somewhere. */
  installed_count: number;
  total_bytes: number;
  last_import: LibraryImport | null;
  last_mcp_import: McpImport | null;
  roles: InstallRole[];
  task_roles: InstallRole[];
  caps: {
    file_max_bytes: number;
    item_max_bytes: number;
    item_max_files: number;
    library_max_bytes: number;
    /** The largest SKILL.md or zip an upload takes. */
    upload_max_bytes: number;
  };
  mcp_caps: { servers_max: number; variables_max: number; value_max: number; args_max: number; mask: string };
}

/** One item with its files (no content) and, for a skill, its SKILL.md. */
export interface CatalogItemDetail {
  item: CatalogItem;
  files: { path: string; size_bytes: number; executable: boolean }[];
  skill_md: string | null;
  /** A skill's SKILL.md body, below its frontmatter. */
  content: string | null;
}

/** An install that applies to a project, with its item; inherited ones are global (changed in Settings). */
export interface ProjectInstall extends Install {
  inherited: boolean;
  item: CatalogItem;
}

export interface ProjectInstalls {
  project_id: string;
  /** The project's own installs first, then the global ones that reach its task roles. */
  installs: ProjectInstall[];
  /** How many skills the project wrote. */
  owned_count: number;
  task_roles: InstallRole[];
  skill_caps: SkillCaps;
}

export interface InstallChange {
  install: Install;
  item: CatalogItem;
}

export interface RunLibrary {
  sha256: string | null;
  items: { kind: LibraryKind | null; name: string | null; sha256: string | null; plugin: string | null;
           scope: InstallScope | "manager" | null; project_id: string | null }[];
  error: string | null;
  project_error: string | null;
}

export async function fetchCatalog(): Promise<Catalog> {
  const result = await callV1<Catalog>("/api/v1/catalog_items/list", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchCatalogItem(itemId: string): Promise<CatalogItemDetail> {
  const result = await callV1<CatalogItemDetail>("/api/v1/catalog_items/get", { item_id: itemId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Import (or re-import) this machine's enabled Claude Code plugins and personal skills; new items are installed nowhere. */
export async function importCatalog(): Promise<Catalog> {
  const result = await callV1<Catalog>("/api/v1/catalog_sources/import_machine", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Import (or re-import) this machine's user-level MCP servers (~/.claude.json); new ones are installed nowhere. */
export async function importMcpServers(): Promise<Catalog> {
  const result = await callV1<Catalog>("/api/v1/catalog_sources/import_mcp", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Add an MCP server to the catalog, installed nowhere. 409 when its name is taken. */
export async function createMcpServer(server: { name: string; description?: string } & Partial<McpConfig>): Promise<{
  item: CatalogItem;
}> {
  const result = await callV1<{ item: CatalogItem }>("/api/v1/catalog_sources/create_mcp", server);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Change an MCP server; a field left out stays, and the mask as a value keeps the stored one. */
export async function updateMcpServer(
  itemId: string,
  change: { name?: string; description?: string } & Partial<McpConfig>,
): Promise<{ item: CatalogItem }> {
  const result = await callV1<{ item: CatalogItem }>("/api/v1/catalog_items/update", { item_id: itemId, fields: change });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Remove an item from the catalog with its installs (not a project's own skill). */
export async function deleteCatalogItem(itemId: string): Promise<void> {
  const result = await callV1<{ deleted: string }>("/api/v1/catalog_items/delete", { item_id: itemId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
}

/** Install an item globally or in one project; roles default to every role the scope allows. 409 when it is there. */
export async function installItem(install: {
  item_id: string;
  scope: InstallScope;
  project_id?: string;
  roles?: InstallRole[];
  enabled?: boolean;
}): Promise<InstallChange> {
  const result = await callV1<InstallChange>("/api/v1/installs/create", install);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateInstall(
  installId: string,
  fields: { roles?: InstallRole[]; enabled?: boolean },
): Promise<InstallChange> {
  const result = await callV1<InstallChange>("/api/v1/installs/update", { install_id: installId, ...fields });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Uninstall; the item stays in the catalog. */
export async function uninstall(installId: string): Promise<{ deleted: string; item: CatalogItem }> {
  const result = await callV1<{ deleted: string; item: CatalogItem }>("/api/v1/installs/delete", { install_id: installId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Upload a SKILL.md or a zip of a skill or plugin directory; `name` renames it. Installed nowhere; 409 when the
 * name is taken. `skipped` lists the binary files left out. */
export async function uploadCatalogItem(upload: {
  filename: string;
  content_base64: string;
  name?: string;
}): Promise<{ item: CatalogItem; skipped: LibrarySkipped[] }> {
  const result = await callV1<{ item: CatalogItem; skipped: LibrarySkipped[] }>("/api/v1/catalog_sources/upload", upload);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface GitSource {
  /** An https:// repository URL. */
  url: string;
  /** A branch or tag; the default branch when absent. */
  ref?: string;
  /** A directory in the repository to import from. */
  subpath?: string;
}

/** A plugin or skill found in a repository and what importing it would do. */
export interface GitPreviewItem {
  /** Its directory in the repository (or the subpath): what an import names. */
  path: string;
  kind: LibraryKind;
  name: string;
  description: string;
  version: string;
  file_count: number;
  size_bytes: number;
  /** new; update or unchanged (imported from this URL before); conflict (its name is taken or unusable). */
  status: "new" | "update" | "unchanged" | "conflict";
  reason?: string;
  item_id?: string;
  /** Edited here since it was imported (status update or unchanged). */
  modified?: boolean;
}

export interface GitPreview {
  url: string;
  ref: string | null;
  subpath: string;
  commit: string;
  items: GitPreviewItem[];
  skipped: LibrarySkipped[];
}

export interface GitImport {
  url: string;
  commit: string;
  items: CatalogItem[];
  added: string[];
  updated: string[];
  unchanged: string[];
  skipped: LibrarySkipped[];
}

/** Clone a repository and list its plugins and skills; nothing is added. */
export async function previewGitRepo(source: GitSource): Promise<GitPreview> {
  const result = await callV1<GitPreview>("/api/v1/catalog_sources/git_preview", source);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Import the chosen items of a previewed repository; 409 when a name is taken or the ref moved since `commit`. */
export async function importGitRepo(
  source: GitSource & { commit: string; items: { path: string; name?: string }[] },
): Promise<GitImport> {
  const result = await callV1<GitImport>("/api/v1/catalog_sources/git_import", source);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Write a skill in Settings (origin "ui"); installed nowhere. */
export async function createCatalogSkill(skill: NewProjectSkill): Promise<{ item: CatalogItem }> {
  const result = await callV1<{ item: CatalogItem }>("/api/v1/catalog_sources/create_skill", skill);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Change a Settings, uploaded or git skill; an uploaded or git one is marked modified. */
export async function updateCatalogItem(itemId: string, fields: Partial<NewProjectSkill>): Promise<{ item: CatalogItem }> {
  const result = await callV1<{ item: CatalogItem }>("/api/v1/catalog_items/update", { item_id: itemId, fields });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** What applies to a project: its own installs and the inherited global ones. */
export async function fetchProjectInstalls(projectId: string): Promise<ProjectInstalls> {
  const result = await callV1<ProjectInstalls>("/api/v1/installs/project", { project_id: projectId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

// --- Channel configs ---

export type ChannelRoutingMode = "legacy_bot" | "global_router";
export type AdmitMode = "off" | "mention_only" | "ambient";
export type ReplyAttribution = "prefix" | "explicit_only" | "hidden";

export interface ChannelConfig {
  channel_id: string;
  channel_type: string;
  display_name: string;
  enabled: boolean;
  routing_mode?: ChannelRoutingMode;
  default_admit_mode?: AdmitMode;
  reply_attribution?: ReplyAttribution;
  handoff_context_turns?: number;
  /** Mostly environment variable names; a chat channel's sender allowlist is a list of ids. */
  config: Record<string, unknown>;
  /** Why this channel does not start as configured (its sender allowlist); null when nothing stops it. */
  start_problem?: string | null;
  /** Whether a bot token is stored (the token itself never leaves the server). */
  has_bot_token?: boolean;
  /** The Manager this channel talks to. */
  manager_id: string;
  manager_name: string | null;
  /** One of the three built-in rows (the general Manager's), as opposed to an added bot. */
  builtin: boolean;
  created_at: string;
  updated_at: string;
}

/** A Lark channel's saved settings (`channels.status`). */
export interface LarkStatus {
  /** The channel's bot; profile is empty for lark_bot, and bot is null when unavailable (see `problem`). */
  bot: { name: string; app_id: string; open_id: string; profile: string } | null;
  /** Why the channel would not start (credentials, lark-cli, or an allowlist for another app); null otherwise. */
  problem: string | null;
  /** The app the sender allowlist was made for; open_ids differ per app. */
  allowlist_app_id: string | null;
  /** Names of the allowlist's and the refused senders' open_ids, where the channel knows them. */
  names: Record<string, string>;
  /** The latest senders the allowlist refused, newest first, not on the saved allowlist; `chat_id` is the group
   * chat they last @-mentioned the bot in, null for a direct message. */
  rejected: { open_id: string; name: string | null; count: number; last_at: string; chat_id: string | null }[];
}

/** A person the people search found: their open_id for the channel's app. */
export interface LarkPerson {
  open_id: string;
  name: string;
  email: string;
  department: string;
}

export async function fetchLarkStatus(channelType = "lark", channelId?: string): Promise<LarkStatus> {
  const result = await callV1<LarkStatus>("/api/v1/channels/status", { channel_type: channelType, ...(channelId ? { channel_id: channelId } : {}) });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function searchLarkPeople(query: string, channelType = "lark", channelId?: string): Promise<{ people: LarkPerson[]; complete: boolean }> {
  const result = await callV1<{ people: LarkPerson[]; complete: boolean }>("/api/v1/channels/people", {
    channel_type: channelType, ...(channelId ? { channel_id: channelId } : {}), q: query,
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchChannelConfigs(): Promise<ChannelConfig[]> {
  const result = await callV1<{ configs: ChannelConfig[] }>("/api/v1/channel_configs/list", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.configs;
}

export async function updateChannelConfig(
  channelId: string,
  /** `bot_token`: omitted or the mask ("***") keeps the token; null or "" removes it. */
  fields: Partial<ChannelConfig> & { bot_token?: string | null },
): Promise<ChannelConfig> {
  const result = await callV1<ChannelConfig>("/api/v1/channel_configs/update", { channel_id: channelId, fields });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function createChannelBot(body: {
  channel_type: string;
  manager_id: string;
  display_name?: string;
  enabled?: boolean;
  config?: Record<string, unknown>;
  bot_token?: string;
}): Promise<ChannelConfig> {
  const result = await callV1<ChannelConfig>("/api/v1/channel_configs/create", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function deleteChannelBot(channelId: string): Promise<void> {
  const result = await callV1<{ deleted: string; restart: boolean }>("/api/v1/channel_configs/delete", { channel_id: channelId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
}

/** A chat of a channel: where a dashboard task's gate messages also go. */
export interface GateTarget {
  channel: GateChannel;
  chat: string;
}

/** A chat a channel's sender allowlist lets in (the same list as a schedule's notify targets). */
export interface GateTargetOption extends GateTarget {
  label: string;
  channel_enabled: boolean;
}

/** Where the gate messages of tasks started on the dashboard go besides the task page; null: only the task page. */
export interface GateSettings {
  dashboard_target: GateTarget | null;
  /** Set when the saved chat is no longer on its channel's sender allowlist: gates then go to the task page only. */
  dashboard_target_problem?: string | null;
  targets: GateTargetOption[];
}

export async function fetchGateSettings(): Promise<GateSettings> {
  const result = await callV1<GateSettings>("/api/v1/gate_settings/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Store the dashboard tasks' gate target; 400 for a chat that is not one of `targets`. */
export async function updateGateSettings(dashboardTarget: GateTarget | null): Promise<GateSettings> {
  const result = await callV1<GateSettings>("/api/v1/gate_settings/update", { dashboard_target: dashboardTarget });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface VaultSettings {
  configured: boolean;
  path: string | null;
  writable: string[];
  rules_file: string | null;
  profile_source: string;
  manager_read?: boolean;
  worktree_root?: string | null;
  git: boolean;
  problem: string | null;
  /** Present for the obs-srv backend. The token itself is never returned, only whether one is configured. */
  backend?: "obs-srv";
  obs_srv_url?: string | null;
  token_configured?: boolean;
  obs_srv_token_file?: string | null;
  obs_srv_vault?: string | null;
  /** The vault server's admin address, when the setting names one (the settings page does not edit it). */
  obs_srv_admin_url?: string | null;
  /** The folder the obs-srv backend is confined to, and the scope in force (null: not configured, refused for use). */
  obs_srv_root?: string | null;
  obs_srv_scope?: "root" | "whole_vault" | null;
  /**
   * Read-only obs-srv connection check returned when `knowledge_vault.get` is called with `probe: true`.
   * The token is never included.
   */
  probe?: VaultProbe | null;
}

/** Result of a read-only obs-srv connection check (`knowledge_vault.get` with `probe: true`). No token. */
export interface VaultProbe {
  ok: boolean;
  problem: string | null;
}

export async function fetchVaultSettings(options?: { probe?: boolean }): Promise<VaultSettings> {
  const result = await callV1<VaultSettings>("/api/v1/knowledge_vault/get", options?.probe ? { probe: true } : {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateVaultSettings(body: {
  path?: string | null;
  backend?: "files" | "obs-srv";
  obs_srv_url?: string;
  /** Write-only: sent to set or replace the token, omitted to keep the stored one. */
  obs_srv_token?: string;
  obs_srv_token_file?: string;
  obs_srv_vault?: string | null;
  obs_srv_root?: string | null;
  obs_srv_scope?: "whole_vault";
  writable?: string[];
  rules_file?: string | null;
  profile_source?: string;
  manager_read?: boolean;
  worktree_root?: string | null;
}): Promise<VaultSettings> {
  const result = await callV1<VaultSettings>("/api/v1/knowledge_vault/update", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface ResidentProfileSettings {
  enabled: boolean;
  /** Group turns run outside the main session: the profile is on, or main's session still holds it. */
  group_turns_isolated: boolean;
  group_isolation_reason: "routing" | "profile_on" | "main_holds_profile" | null;
  /** Present only while the stored switch is on: enabled bots with no operator id. */
  missing_operator_ids?: MissingOperatorBot[];
  /** Present when turning the profile on would start restricted sessions the current runtime cannot run. */
  warnings?: SettingWarning[];
}

export async function fetchResidentProfileSettings(): Promise<ResidentProfileSettings> {
  const result = await callV1<ResidentProfileSettings>("/api/v1/profile_settings/get", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateResidentProfileSettings(enabled: boolean): Promise<ResidentProfileSettings> {
  const result = await callV1<ResidentProfileSettings>("/api/v1/profile_settings/update", { enabled });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** Follow one dashboard send by its correlation id; cancelling releases its reply queue. */
export function streamChatReply(
  correlationId: string,
  onEvent: (event: SSEEvent) => void,
  onDone?: () => void,
): () => void {
  return streamChat("reply_events", { correlation_id: correlationId }, onEvent, onDone);
}

/** Follow autonomous messages on a Manager-owned dashboard thread. */
export function streamChatThread(
  sessionId: string,
  onEvent: (event: SSEEvent) => void,
  onDone?: () => void,
  managerId?: string,
): () => void {
  return streamChat("thread_events", {
    session_id: sessionId, ...(managerId ? { manager: managerId } : {}),
  }, onEvent, onDone);
}

function streamChat(
  operation: "reply_events" | "thread_events",
  body: { correlation_id: string } | { session_id: string; manager?: string },
  onEvent: (event: SSEEvent) => void,
  onDone?: () => void,
): () => void {
  const abortController = new AbortController();
  (async () => {
    try {
      const pending = await streamV1<Record<string, unknown>>(
        `/api/v1/operator_chat/${operation}`, body,
        ({ event, data }) => onEvent({ kind: event, payload: data }),
        { signal: abortController.signal },
      );
      if (pending) throw new V1Error(202, "unavailable", pending.impact);
    } catch (error) {
      if (!abortController.signal.aborted && !(error instanceof SessionEndedError)) console.error("Chat SSE error:", error);
    } finally {
      onDone?.();
    }
  })();
  return () => abortController.abort();
}

/** Which gates `gates.list` lists: waiting ones, closed ones (passed, cancelled, skipped) or all. */
export type GateListState = "open" | "closed" | "all";

/** One row of `gates.list`: a gate, its task, and what the list shows beside it. */
export interface GateListRow {
  task: {
    task_id: string;
    name: string;
    status: string;
    group: TaskGroup;
    project_id: string;
    project_name: string;
  };
  gate: UserGate;
  /** The agenda questions still open. */
  agenda_open: number;
  /** The last user or Planner message; null for none. */
  last_message: { role: string; author: string | null; via: string; created_at: string } | null;
}

export interface GateList {
  gates: GateListRow[];
  /** The rows under the filter. */
  total: number;
  /** Counts under the project filter only. */
  counts: { open: number; waiting_user: number; waiting_planner: number; closed: number; all: number };
  limit: number;
  offset: number;
  next_cursor: string | null;
  has_more: boolean;
}

export async function fetchGates(
  filters: {
    state?: GateListState;
    waitingOn?: "user" | "planner";
    projectId?: string;
    limit?: number;
    offset?: number;
    cursor?: string;
    through?: string;
  } = {},
): Promise<GateList> {
  const limit = filters.limit ?? 50;
  const offset = filters.offset ?? 0;
  if (filters.cursor && offset) throw new Error("cursor and offset cannot be combined");
  if (!Number.isInteger(limit) || limit < 1 || limit > 200 || !Number.isInteger(offset) || offset < 0)
    throw new Error("Invalid gate list limit or offset");
  const bounded = !filters.cursor && !filters.through;
  // Keep the first unread identity after the loaded window so closed rows cannot erase its boundary.
  const window = offset + limit + 1;
  const request = async (at: number): Promise<GateList> => {
    const result = await callV1<GateList>("/api/v1/ops/gates/list", {
      ...(filters.state ? { state: filters.state } : {}),
      ...(filters.waitingOn ? { waiting_on: filters.waitingOn } : {}),
      ...(filters.projectId ? { project_id: filters.projectId } : {}),
      limit: bounded ? Math.min(200, window - at) : 200, offset: at,
    });
    if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
    return result;
  };
  // Ordinary reads need only their window and one successor (also bounded for the badge). Reconstruct the complete
  // ordered list only for saved boundaries; the server owns collation when opened_at timestamps tie.
  const list = await request(0);
  const rows = [...list.gates];
  let page = list;
  while (page.has_more && (!bounded || rows.length < window)) {
    if (page.gates.length === 0 || rows.length >= list.total)
      throw new Error("The gate list changed while loading. Retry the request.");
    page = await request(rows.length);
    if (page.total !== list.total) throw new Error("The gate list changed while loading. Retry the request.");
    rows.push(...page.gates);
  }
  const keys = rows.map((row) => JSON.stringify([row.task.task_id, row.gate.step]));
  if (rows.length !== (bounded ? Math.min(window, list.total) : list.total)
    || (page.has_more && rows.length >= list.total) || new Set(keys).size !== keys.length)
    throw new Error("The gate list changed while loading. Retry the request.");
  const positions = new Map(keys.map((key, index) => [key, index]));
  const boundary = (raw: string, side: "after" | "through"): number => {
    let saved: { keys: string[]; end: number };
    try { saved = JSON.parse(raw); } catch { throw new Error("Invalid gate list cursor"); }
    if (!saved || !Array.isArray(saved.keys) || !saved.keys.every((key) => typeof key === "string")
      || !Number.isInteger(saved.end) || saved.end < 0 || saved.end > saved.keys.length)
      throw new Error("Invalid gate list cursor");
    for (const key of saved.keys.slice(0, saved.end).reverse()) {
      const index = positions.get(key);
      if (index !== undefined) return index + 1;
    }
    for (const key of saved.keys.slice(saved.end)) {
      const index = positions.get(key);
      if (index !== undefined) return index;
    }
    if (rows.length === 0) return 0;
    // Only a previously exhausted window may restart without a surviving boundary. Otherwise fail closed.
    if (side === "through" && saved.end === saved.keys.length) return rows.length;
    throw new Error("The gate list changed while loading. Retry the request.");
  };
  const start = filters.cursor ? boundary(filters.cursor, "after") : offset;
  const stop = filters.through ? boundary(filters.through, "through") : rows.length;
  const gates = rows.slice(start, Math.max(start, Math.min(start + limit, stop)));
  const end = start + gates.length;
  return { ...list, gates, limit, offset, has_more: end < list.total,
    next_cursor: gates.length || end < list.total ? JSON.stringify({ keys, end }) : null };
}

// --- Managers: each with its own duty, tools, task visibility and task templates ---

export type ManagerTools = "all" | "tasks";
export type TaskScope = "all" | "own" | "projects";
export type TaskPolicy = "free" | "templates_only";

export interface TemplateInput {
  key: string;
  label: string;
  kind: "text" | "url";
  required: boolean;
  pattern: string;
  hint: string;
}

export interface TaskTemplate {
  key: string;
  name: string;
  description: string;
  project_id: string | null;
  work_dir: string;
  workspace_mode: "worktree" | "in_place" | null;
  requirement: string;
  planner_instructions: string;
  profiles: Partial<Record<"planner" | "worker" | "reviewer", string>>;
  role_templates: string[];
  inputs: TemplateInput[];
  updated_at: string;
}

export type TaskTemplateFields = Omit<TaskTemplate, "key" | "updated_at">;

export type ManagerRoutingMode = "global" | "explicit_only" | "off";
export type ManagerAccessScope = "operator_only" | "all_admitted";

export interface ManagerInfo {
  id: string;
  name: string;
  description: string;
  builtin: boolean;
  enabled: boolean;
  archived?: boolean;
  tools: ManagerTools;
  task_scope: TaskScope;
  scope_project_ids: string[];
  task_policy: TaskPolicy;
  idle_timeout_seconds: number;
  routing_aliases?: string[];
  routing_hint?: string;
  routing_mode?: ManagerRoutingMode;
  access_scope?: ManagerAccessScope;
  default_scope_id?: string | null;
  routing_priority?: number;
  system_prompt: string | null;
  profile_id: string | null;
  profile_name: string | null;
  templates: TaskTemplate[];
  revision: number;
  created_at: string;
  updated_at: string;
  state: { running: boolean; busy: boolean; healthy: boolean; sync: "ok" | "pending"; sync_error?: string };
  spend: { today_usd: number; last_7d_usd: number; runs_today: number };
}

export interface ManagerFields {
  key?: string;
  name?: string;
  description?: string;
  system_prompt?: string | null;
  profile_id?: string | null;
  tools?: ManagerTools;
  task_scope?: TaskScope;
  scope_project_ids?: string[];
  task_policy?: TaskPolicy;
  idle_timeout_seconds?: number;
  routing_aliases?: string[];
  routing_hint?: string;
  routing_mode?: ManagerRoutingMode;
  access_scope?: ManagerAccessScope;
  default_scope_id?: string | null;
  routing_priority?: number;
  enabled?: boolean;
  archived?: boolean;
}

/** A token for an agent or script that uses Looper through loopercli; the token itself is never listed. */
export interface ApiClient {
  id: string;
  name: string;
  created_at: string;
  last_used_at: string | null;
}

export async function fetchApiClients(): Promise<ApiClient[]> {
  const result = await callV1<{ clients: ApiClient[] }>("/api/v1/clients/list", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.clients;
}

/** Add a client; the answer holds its token, which the server shows once and does not keep. */
export async function createApiClient(name: string): Promise<{ client: ApiClient; token: string }> {
  const result = await callV1<{ client: ApiClient; token: string }>("/api/v1/clients/create", { name });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function revokeApiClient(id: string): Promise<void> {
  const result = await callV1<{ revoked: string }>("/api/v1/clients/revoke", { client_id: id });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
}

type ManagerView = Omit<ManagerInfo, "state" | "spend"> & Partial<Pick<ManagerInfo, "state" | "spend">>;
type ManagersSnapshot = { managers: ManagerView[]; max_enabled: number };

export async function fetchManagers(): Promise<ManagerInfo[]> {
  const result = await callV1<{ managers: ManagerInfo[]; max_enabled: number }>("/api/v1/managers/list", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.managers;
}

export async function createManager(body: ManagerFields): Promise<{ manager: ManagerView }> {
  const result = await callV1<{ manager: ManagerView }>("/api/v1/managers/create", body);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export class ManagerUpdateConfirmation extends V1Error {
  readonly confirmation: V1PendingConfirmation;

  constructor(confirmation: V1PendingConfirmation) {
    super(202, "needs_confirmation", confirmation.impact);
    this.confirmation = confirmation;
  }
}

export async function updateManager(id: string, body: ManagerFields): Promise<{ manager: ManagerView }> {
  const result = await callV1<{ manager: ManagerView }>("/api/v1/managers/update", { manager_id: id, fields: body });
  if ("status" in result) throw new ManagerUpdateConfirmation(result);
  return result;
}

export async function confirmManagerUpdate(confirmation: V1PendingConfirmation): Promise<{ manager: ManagerView }> {
  const result = await confirmV1<{ manager: ManagerView }>(confirmation.confirmation_id, confirmation.session);
  if ("status" in result) throw new ManagerUpdateConfirmation(result);
  return result;
}

export async function deleteManager(
  id: string,
  options?: { reassign_dependents?: boolean },
): Promise<ManagersSnapshot> {
  const payload: { manager_id: string; reassign_dependents?: boolean } = { manager_id: id };
  if (options?.reassign_dependents) payload.reassign_dependents = true;
  const result = await callV1<ManagersSnapshot>("/api/v1/managers/delete", payload);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function putManagerTemplate(id: string, key: string, body: TaskTemplateFields): Promise<ManagersSnapshot> {
  const result = await callV1<ManagersSnapshot>("/api/v1/manager_templates/put", { manager_id: id, key, ...body });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function deleteManagerTemplate(id: string, key: string): Promise<ManagersSnapshot> {
  const result = await callV1<ManagersSnapshot>("/api/v1/manager_templates/delete", { manager_id: id, key });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/** A reusable workflow; task detail holds the immutable creation snapshot. */
export interface Workflow {
  key: string; name: string; description: string;
  profiles: Partial<Record<TaskRole, string>>;
  roles: { key: string; kind: "work" | "review"; role_prompt: string; profile_id?: string | null }[];
  work_role: string | null;
  review_panel: { members: string[]; accept_when: Condition } | null;
  max_step_retries: number | null;
  verification: { role: string; max_rounds: number } | null;
}
export async function fetchWorkflows(): Promise<Workflow[]> {
  const result = await callV1<{ workflows: Workflow[] }>("/api/v1/workflows/list", {});
  if ("status" in result) throw new Error(result.impact);
  return result.workflows;
}
export async function previewWorkflow(key: string, project_id: string | null, profiles: Partial<Record<TaskRole, string>>): Promise<string[]> {
  const result = await callV1<{ lines: string[] }>("/api/v1/workflows/preview", { key, project_id, profiles });
  if ("status" in result) throw new Error(result.impact);
  return result.lines;
}
export async function putWorkflow(definition: unknown): Promise<void> {
  const result = await callV1("/api/v1/workflows/put", definition);
  if (result && typeof result === "object" && "impact" in result) throw new Error(String(result.impact));
}
export async function deleteWorkflow(key: string, confirmation?: V1PendingConfirmation): Promise<void | V1PendingConfirmation> {
  const result = confirmation ? await confirmV1<{ deleted: string }>(confirmation.confirmation_id, confirmation.session)
    : await callV1<{ deleted: string }>("/api/v1/workflows/delete", { key });
  if ("status" in result) return result;
}

// --- Mobile Devices & Direct APNs Push ---

export type MobileDeviceScope = "full" | "read_only";
export type MobilePushEnvironment = "production" | "sandbox";
export type MobilePushEventKey = "gate_opened" | "client_confirm" | "cost_hold" | "task_completed" | "oncall_alert";

export interface MobileDevice {
  device_id: string;
  name: string;
  platform: "ios" | "android" | "macos" | "windows" | "linux";
  os_version: string;
  app_version: string;
  scope: MobileDeviceScope;
  token_prefix: string;
  push_provider: "apns" | "apns_sandbox" | "fcm" | "none";
  has_push_token: boolean;
  live_activity_count: number;
  last_seen_at: string | null;
  last_ip_hint: string;
  created_at: string;
  revoked_at: string | null;
  active: boolean;
}

export interface MobileDevicesList {
  devices: MobileDevice[];
  default_server_url: string;
}

export type MobilePairingMode = "both" | "direct" | "relay";
export type RemoteAccessEndpointKind = "direct_lan" | "direct_public" | "relay";
export type RemoteAccessTlsMode = "off" | "custom" | "self_signed";
export type RemoteAccessRelayState =
  | "disabled"
  | "stopped"
  | "connecting"
  | "connected"
  | "reconnecting"
  | "auth_failed";

export interface RemoteAccessEndpoint {
  url: string;
  kind: RemoteAccessEndpointKind;
  tls_pinned: boolean;
}

export interface RemoteAccessDirectStatus {
  listen_host: string;
  listen_port: number;
  tls_mode: RemoteAccessTlsMode;
  cert_sha256: string | null;
  allow_private_lan_http: boolean;
  public_url: string;
  bonjour_enabled: boolean;
  bonjour_active: boolean;
  loopback_only?: boolean;
  advertised_urls: string[];
}

export interface RemoteAccessRelayStatus {
  enabled: boolean;
  state: RemoteAccessRelayState;
  url: string;
  slug: string;
  public_url: string;
  has_token: boolean;
  connected_since: string | null;
  active_streams: number;
  reconnect_count: number;
  last_error: string | null;
}

export interface RemoteAccessStatus {
  direct: RemoteAccessDirectStatus;
  relay: RemoteAccessRelayStatus;
  recommended_endpoints: RemoteAccessEndpoint[];
}

export interface MobilePairingPayload {
  code: string;
  pairing_uri: string;
  server_url: string;
  server_name: string;
  scope: MobileDeviceScope;
  label: string;
  expires_at: string;
  ttl_seconds: number;
  endpoints?: RemoteAccessEndpoint[];
  cert_sha256?: string | null;
  loopback_only?: boolean;
}

export interface MobilePushStatus {
  enabled: boolean;
  configured: boolean;
  team_id: string;
  key_id: string;
  bundle_id: string;
  p8_key_path: string;
  p8_key_valid: boolean;
  p8_key_error: string;
  h2_available: boolean;
  environment: MobilePushEnvironment;
  events: Record<MobilePushEventKey, boolean>;
  cooldown_seconds: number;
  stats_24h: { sent: number; failed: number; skipped: number };
  active_push_devices: number;
}

export interface MobilePushTestResult {
  dry_run: boolean;
  attempted: number;
  sent: number;
  failed: number;
  skipped: number;
  results: {
    device_id: string;
    status: "sent" | "failed" | "skipped";
    apns_status: number | null;
    error_code: string;
    token_cleared: boolean;
  }[];
}

export async function fetchMobileDevices(includeRevoked = true): Promise<MobileDevicesList> {
  const result = await callV1<MobileDevicesList>("/api/v1/mobile_devices/list", { include_revoked: includeRevoked });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function createMobilePairingCode(params: {
  label?: string;
  scope?: MobileDeviceScope;
  public_url?: string;
  mode?: MobilePairingMode;
  ttl_seconds?: number;
}): Promise<MobilePairingPayload> {
  const payload: Record<string, unknown> = {};
  if (params.label !== undefined && params.label.trim()) payload.label = params.label.trim();
  if (params.scope) payload.scope = params.scope;
  if (params.public_url !== undefined && params.public_url.trim()) payload.public_url = params.public_url.trim();
  if (params.mode) payload.mode = params.mode;
  if (params.ttl_seconds !== undefined) payload.ttl_seconds = params.ttl_seconds;
  const result = await callV1<MobilePairingPayload>("/api/v1/mobile_devices/pair_create", payload);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateMobileDevice(params: {
  device_id: string;
  name?: string;
  scope?: MobileDeviceScope;
}): Promise<MobileDevice> {
  const result = await callV1<{ device: MobileDevice }>("/api/v1/mobile_devices/update", params);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.device;
}

export async function revokeMobileDevice(deviceId: string): Promise<{ revoked: string; closed_streams: number }> {
  const result = await callV1<{ revoked: string; closed_streams: number }>("/api/v1/mobile_devices/revoke", {
    device_id: deviceId,
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchMobilePushStatus(): Promise<MobilePushStatus> {
  const result = await callV1<MobilePushStatus>("/api/v1/mobile_push/status", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function configureMobilePush(params: {
  enabled?: boolean;
  team_id?: string;
  key_id?: string;
  bundle_id?: string;
  p8_key_path?: string;
  environment?: MobilePushEnvironment;
  events?: Partial<Record<MobilePushEventKey, boolean>>;
  cooldown_seconds?: number;
}): Promise<MobilePushStatus> {
  const result = await callV1<MobilePushStatus>("/api/v1/mobile_push/configure", params);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function testMobilePush(params: {
  device_id?: string;
  dry_run?: boolean;
  title?: string;
  body?: string;
}): Promise<MobilePushTestResult> {
  const result = await callV1<MobilePushTestResult>("/api/v1/mobile_push/test", params);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface IosUdidCaptured {
  udid: string;
  product: string;
  version: string;
  device_name: string;
  source: string;
  captured_at: string;
  synced_to_desktop: boolean;
}

export interface IosUdidWatchCreate {
  watch_id: string;
  expires_at: string;
  ttl_seconds: number;
  help_url: string;
  base_url: string;
  loopback_only: boolean;
  is_https: boolean;
  endpoints: RemoteAccessEndpoint[];
}

export interface IosUdidWatchPoll {
  watch_id: string;
  active: boolean;
  expires_at: string | null;
  captured: IosUdidCaptured | null;
}

export interface IosUsbDevice {
  udid: string;
  name: string;
  os_version: string;
  model: string;
  source: string;
}

export interface IosUsbDetectResult {
  supported: boolean;
  devices: IosUsbDevice[];
}

export async function createIosUdidWatch(params?: {
  public_url?: string;
  ttl_seconds?: number;
}): Promise<IosUdidWatchCreate> {
  const payload: Record<string, unknown> = {};
  if (params?.public_url && params.public_url.trim()) payload.public_url = params.public_url.trim();
  if (params?.ttl_seconds !== undefined) payload.ttl_seconds = params.ttl_seconds;
  const result = await callV1<IosUdidWatchCreate>("/api/v1/mobile_devices/udid_watch_create", payload);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function pollIosUdidWatch(watchId: string): Promise<IosUdidWatchPoll> {
  const result = await callV1<IosUdidWatchPoll>("/api/v1/mobile_devices/udid_watch_poll", { watch_id: watchId });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function detectUsbIosDevices(): Promise<IosUsbDetectResult> {
  const result = await callV1<IosUsbDetectResult>("/api/v1/mobile_devices/ios_usb_detect", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchRemoteAccessStatus(): Promise<RemoteAccessStatus> {
  const result = await callV1<RemoteAccessStatus>("/api/v1/remote_access/status", {});
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function configureRemoteAccessDirect(params: {
  allow_private_lan_http?: boolean;
  public_url?: string;
  bonjour_enabled?: boolean;
}): Promise<RemoteAccessStatus> {
  const result = await callV1<RemoteAccessStatus>("/api/v1/remote_access/configure_direct", params);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function configureRemoteAccessRelay(params: {
  enabled?: boolean;
  url?: string;
  slug?: string;
  token?: string;
  public_url?: string;
}): Promise<RemoteAccessStatus> {
  const result = await callV1<RemoteAccessStatus>("/api/v1/remote_access/configure_relay", params);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function joinRemoteAccessRelay(params: {
  relay_url: string;
  slug: string;
  join_secret: string;
}): Promise<RemoteAccessStatus> {
  const result = await callV1<RemoteAccessStatus>("/api/v1/remote_access/relay_join", params);
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export type WorkspaceEnvProviderKind = "local" | "ssh_devbox" | "recipe";
export type WorkspaceEnvInstanceState =
  | "provisioning"
  | "ready"
  | "suspended"
  | "destroying"
  | "destroyed"
  | "failed";

export interface WorkspaceEnvConfig {
  project_id: string;
  hooks_enabled: boolean;
  copy_files: string[];
  setup_command: string;
  teardown_command: string;
  hook_timeout_seconds: number;
  provider_kind: WorkspaceEnvProviderKind;
  ssh_host: string;
  remote_workdir: string;
  create_command: string;
  resume_command: string;
  suspend_command: string;
  destroy_command: string;
  updated_at: string | null;
}

export interface WorkspaceEnvRepoYamlSummary {
  found: boolean;
  source: string | null;
  error: string | null;
}

export interface WorkspaceEnvInstance {
  instance_id: string;
  project_id: string;
  task_id: string | null;
  provider_kind: WorkspaceEnvProviderKind;
  state: WorkspaceEnvInstanceState;
  endpoint_meta: Record<string, unknown>;
  last_error: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface WorkspaceEnvProvisionResult {
  ok: boolean;
  instance: WorkspaceEnvInstance;
  stdout: string;
  stderr: string;
  error: string;
  duration_ms: number;
}

export interface WorkspaceEnvReapResult {
  ok: boolean;
  instance: WorkspaceEnvInstance;
  stdout: string;
  stderr: string;
  error: string;
}

export async function fetchProjectWorkspaceEnv(
  projectId: string,
): Promise<{ config: WorkspaceEnvConfig; repo_yaml: WorkspaceEnvRepoYamlSummary }> {
  const result = await callV1<{ config: WorkspaceEnvConfig; repo_yaml: WorkspaceEnvRepoYamlSummary }>(
    "/api/v1/workspace_env/get_project",
    { project_id: projectId },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateProjectWorkspaceEnv(
  projectId: string,
  patch: Partial<Omit<WorkspaceEnvConfig, "project_id" | "updated_at">>,
): Promise<WorkspaceEnvConfig> {
  const result = await callV1<{ config: WorkspaceEnvConfig }>(
    "/api/v1/workspace_env/update_project",
    { project_id: projectId, ...patch },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.config;
}

export async function listWorkspaceEnvInstances(params: {
  project_id?: string;
  task_id?: string;
  include_destroyed?: boolean;
  limit?: number;
} = {}): Promise<WorkspaceEnvInstance[]> {
  const result = await callV1<{ instances: WorkspaceEnvInstance[] }>(
    "/api/v1/workspace_env/list_instances",
    params,
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.instances;
}

export async function provisionWorkspaceEnvTest(
  projectId: string,
  taskId?: string | null,
): Promise<WorkspaceEnvProvisionResult> {
  const result = await callV1<WorkspaceEnvProvisionResult>(
    "/api/v1/workspace_env/provision_test",
    { project_id: projectId, ...(taskId != null ? { task_id: taskId } : {}) },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function reapWorkspaceEnvInstance(
  instanceId: string,
): Promise<WorkspaceEnvReapResult> {
  const result = await callV1<WorkspaceEnvReapResult>(
    "/api/v1/workspace_env/reap_instance",
    { instance_id: instanceId },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export type ExecutionHostKind = "local" | "ssh_devbox" | "container_runner" | "recipe";
export type ExecutionHostDoctorStatus = "unknown" | "pass" | "warn" | "fail";

export interface ExecutionHost {
  host_id: string;
  name: string;
  host_kind: ExecutionHostKind;
  ssh_host: string;
  remote_workdir: string;
  container_image: string;
  recipe_config_json: Record<string, unknown>;
  broker_tunnel_required: boolean;
  max_concurrent_runs: number;
  enabled: boolean;
  last_doctor_status: ExecutionHostDoctorStatus;
  last_doctor_at: string | null;
  last_doctor_json: Record<string, unknown>;
  created_at: string | null;
  updated_at: string | null;
}

export interface ExecutionHostDoctorCheck {
  check_id: string;
  status: "pass" | "warn" | "fail";
  summary: string;
  fix_hint: string;
  details: Record<string, unknown>;
  duration_ms: number;
}

export interface ExecutionHostDoctorReport {
  host_id: string | null;
  host_name: string;
  host_kind: ExecutionHostKind;
  status: "pass" | "warn" | "fail";
  duration_ms: number;
  checks: ExecutionHostDoctorCheck[];
}

export interface ExecutionHostReapReport {
  dry_run: boolean;
  scanned: number;
  reaped: number;
  failed: number;
  skipped: number;
  escalated: number;
  candidates: Record<string, unknown>[];
  results: Record<string, unknown>[];
}

export async function listExecutionHosts(params: {
  enabled_only?: boolean;
  host_kind?: ExecutionHostKind;
} = {}): Promise<{ remote_execution_enabled: boolean; hosts: ExecutionHost[] }> {
  const result = await callV1<{ remote_execution_enabled: boolean; hosts: ExecutionHost[] }>(
    "/api/v1/execution_hosts/list",
    params,
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function upsertExecutionHost(params: {
  name: string;
  host_kind: ExecutionHostKind;
  ssh_host?: string;
  remote_workdir?: string;
  container_image?: string;
  broker_tunnel_required?: boolean;
  max_concurrent_runs?: number;
  enabled?: boolean;
}): Promise<ExecutionHost> {
  const result = await callV1<{ host: ExecutionHost }>(
    "/api/v1/execution_hosts/upsert",
    params,
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.host;
}

export async function deleteExecutionHost(host: string): Promise<boolean> {
  const result = await callV1<{ deleted: boolean }>(
    "/api/v1/execution_hosts/delete",
    { host },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result.deleted;
}

export async function runExecutionHostDoctor(params: {
  host?: string;
  project_id?: string;
  persist?: boolean;
} = {}): Promise<ExecutionHostDoctorReport> {
  const result = await callV1<ExecutionHostDoctorReport>(
    "/api/v1/execution_hosts/doctor",
    params,
  );
  if ("impact" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function reapExecutionHostOrphans(params: {
  host?: string;
  stale_minutes?: number;
  dry_run?: boolean;
  force?: boolean;
} = {}): Promise<ExecutionHostReapReport> {
  const result = await callV1<ExecutionHostReapReport>(
    "/api/v1/execution_hosts/reap_orphans",
    params,
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface TaskFileEntry {
  path: string;
  kind: "file" | "dir";
  size: number;
}

export interface TaskFileTreeResponse {
  task_id: string;
  kind: "ok" | "unavailable";
  entries: TaskFileEntry[];
  truncated: boolean;
  reason: "workspace_missing" | "io_error" | null;
}

export interface TaskFileReadResponse {
  task_id: string;
  kind: "ok" | "unavailable";
  path: string;
  encoding: "utf-8" | "base64" | null;
  mime_type: string | null;
  content: string;
  size: number;
  truncated: boolean;
  binary: boolean;
  sha256?: string | null;
  reason: "workspace_missing" | "not_found" | "not_a_file" | "io_error" | null;
}

export interface TaskFileWriteResponse {
  path: string;
  sha256: string;
  bytes_written: number;
}

export interface TaskLocalPort {
  port: number;
  host: string;
  process: string;
  pid: number;
  url: string;
}

export interface TaskPortsResponse {
  task_id: string;
  ports: TaskLocalPort[];
}

export async function fetchTaskFilesList(
  taskId: string,
  maxEntries = 500,
  signal?: AbortSignal,
): Promise<TaskFileTreeResponse> {
  const result = await callV1<TaskFileTreeResponse>(
    "/api/v1/tasks/files_list",
    { task_id: taskId, max_entries: maxEntries },
    { signal },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchTaskFileRead(
  taskId: string,
  path: string,
  maxBytes?: number,
  signal?: AbortSignal,
): Promise<TaskFileReadResponse> {
  const body: Record<string, unknown> = { task_id: taskId, path };
  if (typeof maxBytes === "number") body.max_bytes = maxBytes;
  const result = await callV1<TaskFileReadResponse>("/api/v1/tasks/file_read", body, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function writeTaskFile(
  taskId: string,
  path: string,
  content: string,
  expectedSha256: string,
  signal?: AbortSignal,
): Promise<TaskFileWriteResponse> {
  const result = await callV1<TaskFileWriteResponse>(
    "/api/v1/tasks/file_write",
    {
      task_id: taskId,
      path,
      content,
      expected_sha256: expectedSha256,
    },
    { signal },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchTaskPortsList(
  taskId: string,
  signal?: AbortSignal,
): Promise<TaskPortsResponse> {
  const result = await callV1<TaskPortsResponse>("/api/v1/tasks/ports_list", { task_id: taskId }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface TaskGitFile {
  path: string;
  status: string;
  staged: boolean;
}

export interface TaskGitCommit {
  sha: string;
  subject: string;
  author: string;
  at: string;
}

export interface TaskGitStatusResponse {
  task_id: string;
  kind: "ok" | "unavailable";
  branch: string | null;
  base_branch: string | null;
  ahead: number;
  behind: number;
  files: TaskGitFile[];
  commits: TaskGitCommit[];
  reason: string | null;
}

export interface TaskGitCommitPushResponse {
  ok: boolean;
  commit_sha: string | null;
  branch: string | null;
  pushed: boolean;
  error: string | null;
}

export interface TaskPrInfo {
  number: number;
  url: string;
  title: string;
  state: string;
  merge_state_status: string | null;
  head_ref: string;
  base_ref: string;
}

export interface TaskPrCheck {
  name: string;
  state: string;
  bucket: "pass" | "fail" | "pending" | "skipping" | "cancel" | "unknown";
  link: string | null;
  description: string;
  log_snippet: string | null;
}

export interface TaskPrReviewComment {
  id: string;
  author: string;
  body: string;
  path: string | null;
  line: number | null;
  state: string | null;
  url: string | null;
  created_at: string | null;
  resolved: boolean;
}

export interface TaskPrStatusResponse {
  task_id: string;
  kind: "ok" | "no_pr" | "gh_unavailable" | "unavailable";
  pr: TaskPrInfo | null;
  checks: TaskPrCheck[];
  review_comments: TaskPrReviewComment[];
  reason: string | null;
}

export interface TaskPrCreateResponse {
  ok: boolean;
  url: string | null;
  number: number | null;
  error: string | null;
}

export async function fetchTaskGitStatus(taskId: string, signal?: AbortSignal): Promise<TaskGitStatusResponse> {
  const result = await callV1<TaskGitStatusResponse>("/api/v1/tasks/git_status", { task_id: taskId }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function commitAndPushTaskGit(params: {
  task_id: string;
  paths: string[];
  message: string;
  push?: boolean;
}): Promise<TaskGitCommitPushResponse> {
  const result = await callV1<TaskGitCommitPushResponse>("/api/v1/tasks/git_commit_push", {
    task_id: params.task_id,
    paths: params.paths,
    message: params.message,
    push: params.push ?? false,
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchTaskPrStatus(taskId: string, signal?: AbortSignal): Promise<TaskPrStatusResponse> {
  const result = await callV1<TaskPrStatusResponse>("/api/v1/tasks/pr_status", { task_id: taskId }, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function createTaskPr(params: {
  task_id: string;
  title: string;
  body?: string;
  draft?: boolean;
  push_first?: boolean;
}): Promise<TaskPrCreateResponse> {
  const result = await callV1<TaskPrCreateResponse>("/api/v1/tasks/pr_create", {
    task_id: params.task_id,
    title: params.title,
    body: params.body ?? "",
    draft: params.draft ?? false,
    push_first: params.push_first ?? true,
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

// --- Profiles list, Quick Squad & operator AgentRoom directives ---

export async function fetchProfilesList(signal?: AbortSignal): Promise<{ profiles: AgentProfile[] }> {
  const result = await callV1<{ profiles: AgentProfile[] }>("/api/v1/profiles/list", {}, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export type QuickSquadRoleKind = "work" | "review";

export interface QuickSquadMember {
  name: string;
  kind: QuickSquadRoleKind;
  profile_id?: string | null;
  instructions: string;
}

export interface QuickSquadPreset {
  id: string;
  name: string;
  description: string;
  builtin: boolean;
  updated_at: string | null;
  members: QuickSquadMember[];
}

export interface QuickSquadLaunchPayload {
  project_id: string;
  title: string;
  goal: string;
  members: QuickSquadMember[];
  save_preset_name?: string | null;
  work_dir?: string;
  workspace_mode?: "in_place" | "worktree";
}

export interface QuickSquadLaunchResult {
  task_id: string;
  status: string;
  created_at: string;
  project_id: string;
  title: string;
  members: { role_key: string; name: string; kind: QuickSquadRoleKind; profile_id: string | null }[];
  saved_preset: QuickSquadPreset | null;
}

export async function fetchQuickSquadPresets(signal?: AbortSignal): Promise<{ presets: QuickSquadPreset[] }> {
  const result = await callV1<{ presets: QuickSquadPreset[] }>("/api/v1/quick_squad/presets_list", {}, { signal });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function saveQuickSquadPreset(payload: {
  name: string;
  description?: string;
  members: QuickSquadMember[];
}): Promise<{ preset: QuickSquadPreset; presets: QuickSquadPreset[] }> {
  const result = await callV1<{ preset: QuickSquadPreset; presets: QuickSquadPreset[] }>(
    "/api/v1/quick_squad/presets_save",
    payload,
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function deleteQuickSquadPreset(id: string): Promise<{ deleted: string; presets: QuickSquadPreset[] }> {
  const result = await callV1<{ deleted: string; presets: QuickSquadPreset[] }>(
    "/api/v1/quick_squad/presets_delete",
    { id },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function launchQuickSquad(payload: QuickSquadLaunchPayload): Promise<QuickSquadLaunchResult> {
  const result = await callV1<QuickSquadLaunchResult>("/api/v1/quick_squad/launch", payload);
  if ("confirmation_id" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export interface TaskRoomPostResult {
  id: number;
  message: {
    id: number;
    from: string;
    to: "all" | string[];
    kind: RoomMessageKind;
    body: string;
    via?: string;
    at?: string;
  };
  delivery: Record<string, unknown>[];
}

export async function postTaskRoomMessage(
  taskId: string,
  payload: { to?: string[]; body: string; kind?: "announce" | "info" | "question" },
): Promise<TaskRoomPostResult> {
  const result = await callV1<TaskRoomPostResult>("/api/v1/tasks/room_post", {
    task_id: taskId,
    ...(payload.to && payload.to.length > 0 ? { to: payload.to } : {}),
    body: payload.body,
    kind: payload.kind ?? "announce",
  });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

// --- Multi-Model Brainstorm Room ---

export type BrainstormRoomStatus = "draft" | "round1_ready" | "critiqued" | "discussing" | "completed";
export type BrainstormAuthorKind = "seat" | "moderator" | "operator";
export type BrainstormMessageStatus = "completed" | "failed";

export interface BrainstormSeat {
  seat_id: string;
  label: string;
  profile_id: string;
  lens: string;
}

export interface BrainstormSeatInput {
  seat_id?: string;
  label?: string;
  profile_id: string;
  lens?: string;
}

export interface BrainstormRoom {
  room_id: string;
  title: string;
  topic: string;
  project_id: string | null;
  status: BrainstormRoomStatus;
  seats: BrainstormSeat[];
  moderator_profile_id: string | null;
  max_hops: number;
  budget_cap_usd: number;
  spent_usd: number;
  consensus_markdown: string;
  converted_task_id: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface BrainstormMessage {
  message_id: string;
  room_id: string;
  round_no: number;
  author_kind: BrainstormAuthorKind;
  seat_id: string | null;
  profile_id: string | null;
  hop: number;
  blind: boolean;
  content: string;
  cost_usd: number;
  record_id: number | null;
  status: BrainstormMessageStatus;
  created_at: string | null;
}

export interface BrainstormRoomDetail {
  room: BrainstormRoom;
  messages: BrainstormMessage[];
  current_hop: number;
  remaining_budget_usd: number;
}

export interface BrainstormRoundResult extends BrainstormRoomDetail {
  new_messages: BrainstormMessage[];
}

export interface BrainstormAskResult extends BrainstormRoundResult {
  targeted_seat_ids: string[];
  hop: number;
}

export interface BrainstormSynthesizeResult extends BrainstormRoomDetail {
  message: BrainstormMessage;
  consensus_markdown: string;
}

export interface BrainstormExportErdResult {
  room_id: string;
  filename: string;
  markdown: string;
  saved_path: string | null;
}

export interface BrainstormConvertTaskResult {
  room: BrainstormRoom;
  task_id: string;
  status: string;
  project_id: string;
  title: string;
  created_at: string;
}

export async function fetchBrainstormRooms(
  params?: { project_id?: string | null; status?: BrainstormRoomStatus | null; limit?: number },
  signal?: AbortSignal,
): Promise<{ rooms: BrainstormRoom[] }> {
  const result = await callV1<{ rooms: BrainstormRoom[] }>("/api/v1/brainstorm/list", params ?? {}, { signal });
  if ("confirmation_id" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function fetchBrainstormRoom(roomId: string, signal?: AbortSignal): Promise<BrainstormRoomDetail> {
  const result = await callV1<BrainstormRoomDetail>("/api/v1/brainstorm/get", { room_id: roomId }, { signal });
  if ("confirmation_id" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function createBrainstormRoom(payload: {
  title: string;
  topic: string;
  project_id?: string | null;
  seats: BrainstormSeatInput[];
  moderator_profile_id?: string | null;
  max_hops?: number;
  budget_cap_usd?: number;
}): Promise<BrainstormRoomDetail> {
  const result = await callV1<BrainstormRoomDetail>("/api/v1/brainstorm/create", payload);
  if ("confirmation_id" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function runBrainstormRound1(roomId: string): Promise<BrainstormRoundResult> {
  const result = await callV1<BrainstormRoundResult>("/api/v1/brainstorm/run_round1", { room_id: roomId });
  if ("confirmation_id" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function runBrainstormCritique(roomId: string): Promise<BrainstormRoundResult> {
  const result = await callV1<BrainstormRoundResult>("/api/v1/brainstorm/run_critique", { room_id: roomId });
  if ("confirmation_id" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function askBrainstormRoom(payload: {
  room_id: string;
  question: string;
  target_seat_ids?: string[];
}): Promise<BrainstormAskResult> {
  const result = await callV1<BrainstormAskResult>("/api/v1/brainstorm/ask", payload);
  if ("confirmation_id" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function synthesizeBrainstormRoom(payload: {
  room_id: string;
  moderator_profile_id?: string | null;
}): Promise<BrainstormSynthesizeResult> {
  const result = await callV1<BrainstormSynthesizeResult>("/api/v1/brainstorm/synthesize", payload);
  if ("confirmation_id" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function exportBrainstormErd(payload: {
  room_id: string;
  filename?: string | null;
}): Promise<BrainstormExportErdResult> {
  const result = await callV1<BrainstormExportErdResult>("/api/v1/brainstorm/export_erd", payload);
  if ("confirmation_id" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function convertBrainstormToTask(payload: {
  room_id: string;
  project_id?: string | null;
  title?: string | null;
  start?: boolean;
}): Promise<BrainstormConvertTaskResult> {
  const result = await callV1<BrainstormConvertTaskResult>("/api/v1/brainstorm/convert_task", payload);
  if ("confirmation_id" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}
