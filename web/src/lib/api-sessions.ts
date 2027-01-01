import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";
import { isMissingOperation, workManagerSub, workTaskSub } from "@/lib/work";

function isPendingConfirmation(value: unknown): value is V1PendingConfirmation {
  return (
    typeof value === "object"
    && value !== null
    && (value as { status?: unknown }).status === "needs_confirmation"
  );
}

export type BotSessionLifecycleState = "active" | "archived";
export type BotSessionRuntimeState = "working" | "needs_you" | "idle";
export type BotSessionStatus = BotSessionRuntimeState | "archived";

export interface BotSessionItem {
  bot_id: string;
  bot_name: string;
  session_key: string;
  chat_session_id: string;
  kind: string;
  channel: string;
  title: string;
  project_id: string | null;
  project_name: string | null;
  worker_project_ids: string[];
  lifecycle_state: BotSessionLifecycleState;
  runtime_state: BotSessionRuntimeState;
  status: BotSessionStatus;
  match_kind?: "primary" | "worker" | string;
  last_error: string | null;
  primary_work_dir: string | null;
  worktree_path: string | null;
  worktree_branch: string | null;
  auto_archive_idle_seconds: number | null;
  legacy_task_id: string | null;
  task_status: string | null;
  coordinator_mode: string | null;
  waiting_gates: number;
  active_worker_count: number;
  total_worker_count: number;
  created_at: string | null;
  last_active_at: string | null;
  archived_at: string | null;
}

export interface ListBotSessionsResult {
  items: BotSessionItem[];
  next_cursor: string | null;
  unsupported?: boolean;
}

export interface WorkerTreeNode {
  node_kind: "worker_session";
  dispatch_id: string;
  parent_dispatch_id: string | null;
  seat_key: string;
  role_kind: "work" | "review" | string;
  role_key: string;
  title: string;
  state: string;
  work_dir: string;
  worktree_mode: string;
  project_id: string | null;
  project_name: string | null;
  tree_depth: number;
  turn_count: number;
  cost_usd: number;
  last_outcome: string | null;
  last_summary: string | null;
  updated_at: string | null;
  children: WorkerTreeNode[];
}

export interface BotSessionTreeRoot {
  node_kind: "bot_session";
  bot_id: string;
  bot_name: string;
  session_key: string;
  chat_session_id: string;
  title: string;
  project_id: string | null;
  project_name: string | null;
  lifecycle_state: BotSessionLifecycleState;
  runtime_state: BotSessionRuntimeState;
  legacy_task_id: string | null;
  tree_depth: number;
  children: WorkerTreeNode[];
}

export interface BotSessionTreeResult {
  root: BotSessionTreeRoot;
  total_workers: number;
  active_workers: number;
  max_depth_reached: number;
}

export interface ProjectBotBreakdown {
  bot_id: string;
  bot_name: string;
  active_sessions: number;
  archived_sessions: number;
  active_workers: number;
  cost_usd: number;
}

export interface ProjectActiveWorktree {
  dispatch_id: string;
  bot_id: string;
  session_key: string;
  seat_key: string;
  state: string;
  work_dir: string;
  updated_at: string | null;
}

export interface ProjectWorkSummary {
  project: {
    project_id: string;
    name: string;
    description: string;
    work_dir: string;
  };
  counts: {
    needs_you: number;
    working: number;
    idle: number;
    active: number;
    archived: number;
  };
  bots_breakdown: ProjectBotBreakdown[];
  active_worktrees: ProjectActiveWorktree[];
  sessions: BotSessionItem[];
  archived_sessions: BotSessionItem[];
}

export interface SendBotSessionResult {
  correlation_id: string;
  bot_id: string;
  session_key: string;
  session_id: string | null;
  auto_restored: boolean;
  handed_off: boolean;
}

function isUnsupportedSessionError(err: unknown): boolean {
  if (isMissingOperation(err)) return true;
  if (err instanceof V1Error && err.status === 404) return true;
  return false;
}

export async function listBotSessions(
  params: {
    bot_id?: string;
    project_id?: string;
    include_worker_projects?: boolean;
    lifecycle_state?: "active" | "archived" | "all";
    runtime_state?: BotSessionRuntimeState;
    query?: string;
    cursor?: string;
    limit?: number;
  } = {},
  signal?: AbortSignal,
): Promise<ListBotSessionsResult> {
  try {
    const res = await callV1<ListBotSessionsResult>("/api/v1/sessions/list", params, { signal });
    if (res && typeof res === "object" && !isPendingConfirmation(res) && Array.isArray(res.items)) {
      return { items: res.items, next_cursor: res.next_cursor ?? null };
    }
    return { items: [], next_cursor: null, unsupported: true };
  } catch (err) {
    if (isUnsupportedSessionError(err)) {
      return { items: [], next_cursor: null, unsupported: true };
    }
    throw err;
  }
}

export async function getBotSession(
  params: {
    bot_id?: string;
    session_key?: string;
    legacy_task_id?: string;
    chat_session_id?: string;
  },
  signal?: AbortSignal,
): Promise<BotSessionItem | null> {
  try {
    const res = await callV1<{ session?: BotSessionItem }>("/api/v1/sessions/get", params, { signal });
    return res && typeof res === "object" && !isPendingConfirmation(res) && res.session ? res.session : null;
  } catch (err) {
    if (isUnsupportedSessionError(err)) return null;
    throw err;
  }
}

export async function createBotSession(params: {
  bot_id?: string;
  title?: string;
  project_id?: string | null;
  primary_work_dir?: string | null;
  initial_message?: string;
  language?: "zh" | "en";
}): Promise<{ session: BotSessionItem; correlation_id: string | null }> {
  const res = await callV1<{ session: BotSessionItem; correlation_id: string | null }>(
    "/api/v1/sessions/create",
    params,
  );
  if (!res || typeof res !== "object" || isPendingConfirmation(res) || !("session" in res)) {
    throw new Error("sessions.create returned an unexpected response");
  }
  return res;
}

export async function updateBotSession(params: {
  bot_id: string;
  session_key: string;
  title?: string | null;
  project_id?: string | null;
  primary_work_dir?: string | null;
  auto_archive_idle_seconds?: number | null;
}): Promise<BotSessionItem> {
  const res = await callV1<{ session: BotSessionItem }>("/api/v1/sessions/update", params);
  if (!res || typeof res !== "object" || isPendingConfirmation(res) || !("session" in res)) {
    throw new Error("sessions.update returned an unexpected response");
  }
  return res.session;
}

export async function fetchBotSessionTree(
  bot_id: string,
  session_key: string,
  signal?: AbortSignal,
): Promise<BotSessionTreeResult | null> {
  try {
    const res = await callV1<BotSessionTreeResult>(
      "/api/v1/sessions/tree",
      { bot_id, session_key },
      { signal },
    );
    if (res && typeof res === "object" && "root" in res && res.root) {
      return res;
    }
    return null;
  } catch (err) {
    if (isUnsupportedSessionError(err)) return null;
    throw err;
  }
}

export async function sendBotSessionMessage(params: {
  bot_id: string;
  session_key: string;
  text: string;
  target_dispatch_id?: string;
  delivery?: "queue" | "steer";
  message_id?: string;
  language?: "zh" | "en";
}): Promise<SendBotSessionResult> {
  const res = await callV1<SendBotSessionResult>("/api/v1/sessions/send", params);
  if (!res || typeof res !== "object" || !("correlation_id" in res)) {
    throw new Error("sessions.send returned an unexpected response");
  }
  return res;
}

export async function archiveBotSession(params: {
  bot_id: string;
  session_key: string;
  force?: boolean;
}): Promise<{ session: BotSessionItem; stopped_workers: Array<{ dispatch_id: string; seat_key: string; tree_depth: number; state: string }> }> {
  const res = await callV1<{
    session: BotSessionItem;
    stopped_workers: Array<{ dispatch_id: string; seat_key: string; tree_depth: number; state: string }>;
  }>("/api/v1/sessions/archive", params);
  if (!res || typeof res !== "object" || isPendingConfirmation(res) || !("session" in res)) {
    throw new Error("sessions.archive returned an unexpected response");
  }
  return res;
}

export async function restoreBotSession(params: {
  bot_id: string;
  session_key: string;
}): Promise<BotSessionItem> {
  const res = await callV1<{ session: BotSessionItem }>("/api/v1/sessions/restore", params);
  if (!res || typeof res !== "object" || isPendingConfirmation(res) || !("session" in res)) {
    throw new Error("sessions.restore returned an unexpected response");
  }
  return res.session;
}

export async function spawnBotSessionWorkers(params: {
  bot_id: string;
  session_key: string;
  parent_dispatch_id?: string;
  project_id?: string;
  work_dir?: string;
  workers: Array<{
    name?: string;
    seat_key?: string;
    role_kind?: "work" | "review";
    role_key?: string;
    role_charter?: string;
    title?: string;
    spec: string;
    profile_id?: string;
    worktree_mode?: "shared" | "worktree";
    work_dir?: string;
    project_id?: string;
    parent_dispatch_id?: string;
    owned_paths?: string[];
    keep_open?: boolean;
    review_mode?: "async" | "on_demand";
  }>;
}): Promise<{ bot_id: string; session_key: string; workers: unknown[] }> {
  const res = await callV1<{ bot_id: string; session_key: string; workers: unknown[] }>(
    "/api/v1/sessions/spawn_workers",
    params,
  );
  if (!res || typeof res !== "object" || !("workers" in res)) {
    throw new Error("sessions.spawn_workers returned an unexpected response");
  }
  return res;
}

export async function fetchProjectWorkSummary(
  project_id: string,
  limit = 50,
  signal?: AbortSignal,
): Promise<ProjectWorkSummary | null> {
  try {
    const res = await callV1<ProjectWorkSummary>(
      "/api/v1/projects/work_summary",
      { project_id, limit },
      { signal },
    );
    if (res && typeof res === "object" && "counts" in res && Array.isArray(res.sessions)) {
      return res;
    }
    return null;
  } catch (err) {
    if (isUnsupportedSessionError(err)) return null;
    throw err;
  }
}

/** Build the workspace hash route for any BotSessionItem (legacy task or workspace/operator session). */
export function botSessionHref(session: Pick<BotSessionItem, "bot_id" | "chat_session_id" | "legacy_task_id">): string {
  if (session.legacy_task_id) {
    return `#work/${workTaskSub(session.legacy_task_id)}`;
  }
  return `#work/${workManagerSub(session.bot_id, session.chat_session_id)}`;
}

export type PromptDeliveryMode =
  | "native_system_prompt"
  | "append_system_prompt"
  | "developer_instructions"
  | "acp_patch_or_rules_file"
  | "first_user_prompt_prepend"
  | "unknown";

export interface SessionPromptSection {
  key: string;
  label: string;
  text: string;
  blob_hash: string | null;
  char_count: number;
  est_tokens: number;
  pct: number;
}

export interface SessionPromptMetadata {
  snapshot_id: string | null;
  session_key: string;
  session_kind: "bot" | "coordinator" | "worker";
  task_id: string | null;
  bot_id: string | null;
  agent_id: string | null;
  runtime_type: string | null;
  model: string | null;
  delivery_mode: PromptDeliveryMode | string;
  delivery_note: string;
  revision: number;
  created_at: string | null;
}

export interface SessionPromptAvailableSession {
  session_key: string;
  session_kind: "bot" | "coordinator" | "worker";
  label: string;
  bot_id: string | null;
  agent_id: string | null;
  worker_id: string | null;
  runtime_type: string | null;
  model: string | null;
  delivery_mode: PromptDeliveryMode | string;
  latest_revision: number;
  updated_at: string | null;
}

export interface SessionPromptRevision {
  revision: number;
  snapshot_id: string;
  system_prompt_char_count: number;
  system_prompt_est_tokens: number;
  delivery_mode: PromptDeliveryMode | string;
  created_at: string | null;
}

export interface SessionPromptSectionChange {
  key: string;
  label: string;
  status: "added" | "removed" | "modified" | "unchanged";
  from_chars: number;
  to_chars: number;
  delta_chars: number;
}

export interface SessionPromptDiff {
  from_revision: number;
  to_revision: number;
  unified_diff: string;
  section_changes: SessionPromptSectionChange[];
}

export interface SessionPromptInspectResult {
  source: "snapshot" | "legacy_fallback" | "empty";
  session: SessionPromptMetadata | null;
  system_prompt: {
    text: string;
    blob_hash: string | null;
    char_count: number;
    est_tokens: number;
    sections: SessionPromptSection[];
  };
  first_user_prompt: {
    text: string;
    blob_hash: string | null;
    char_count: number;
    est_tokens: number;
    captured: boolean;
  };
  available_sessions: SessionPromptAvailableSession[];
  revisions: SessionPromptRevision[];
  diff: SessionPromptDiff | null;
  llmrec: {
    request_count: number;
    task_id: string | null;
    latest_request_id: number | null;
  };
}

export interface SessionPromptInspectParams {
  session_key?: string;
  task_id?: string;
  worker_id?: string;
  bot_id?: string;
  revision?: number;
  compare_revision?: number;
}

export async function inspectSessionPrompt(
  params: SessionPromptInspectParams,
  signal?: AbortSignal,
): Promise<SessionPromptInspectResult> {
  const payload: Record<string, unknown> = {};
  if (params.session_key) payload.session_key = params.session_key;
  if (params.task_id) payload.task_id = params.task_id;
  if (params.worker_id) payload.worker_id = params.worker_id;
  if (params.bot_id) payload.bot_id = params.bot_id;
  if (params.revision !== undefined) payload.revision = params.revision;
  if (params.compare_revision !== undefined) payload.compare_revision = params.compare_revision;
  const res = await callV1<SessionPromptInspectResult>(
    "/api/v1/sessions/prompt_inspect",
    payload,
    { signal },
  );
  if (!res || typeof res !== "object" || !("source" in res) || !("system_prompt" in res)) {
    throw new Error("sessions.prompt_inspect returned an unexpected response");
  }
  return res;
}
