import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";
import { isMissingOperation } from "@/lib/work";

export type LiveWorkerRoleKind = "work" | "review";
export type LiveWorkerState = "starting" | "working" | "idle" | "stopping" | "released" | "failed";
export type LiveWorkerTransportMode = "duplex_chat" | "per_turn_fallback";
export type LiveWorkerWorktreeMode = "shared" | "worktree";
export type LiveWorkerReviewMode = "async" | "on_demand";
export type LiveWorkerReviewVerdict = "pending" | "approved" | "changes_requested" | null;
export type LiveWorkerOutcome = "succeeded" | "failed" | null;
export type LiveWorkerCoordinatorMode = "employee" | "planner";

export type LiveWorkerEventKind =
  | "turn_start"
  | "assistant"
  | "thinking"
  | "tool"
  | "steer"
  | "interrupt"
  | "room"
  | "done"
  | "error";

export type LiveWorkerSendKind = "instruct" | "question" | "answer" | "status";
export type LiveWorkerDeliveryMode = "steer" | "interrupt" | "queue";
export type LiveWorkerInterruptStatus =
  | "interrupted"
  | "steered"
  | "dispatched_idle"
  | "resumed"
  | "queued_after_turn";

export type LiveWorkerStopAction = "interrupt" | "release" | "kill";

export interface LiveWorkerSummary {
  dispatch_id: string;
  task_id: string;
  manager_id: string;
  seat_key: string;
  role_kind: LiveWorkerRoleKind;
  role_key: string;
  role_charter: string;
  title: string;
  state: LiveWorkerState;
  transport_mode: LiveWorkerTransportMode;
  worktree_mode: LiveWorkerWorktreeMode;
  work_dir: string;
  owned_paths: string[];
  turn_count: number;
  cached_input_tokens: number;
  total_input_tokens: number;
  cache_hit_ratio: number;
  review_mode: LiveWorkerReviewMode;
  review_verdict: LiveWorkerReviewVerdict;
  last_reviewed_sha: string | null;
  fast_fix_rounds: number;
  last_outcome: LiveWorkerOutcome;
  last_summary: string | null;
  files_modified: string[];
  keep_open: boolean;
  idle_expires_at: string | null;
  created_at: string;
  updated_at: string;
  ended_at: string | null;
  specialist_id?: string | null;
  project_id?: string | null;
  parent_dispatch_id?: string | null;
  tree_depth?: number;
  dispatch_kind?: "task" | "direct_chat" | "session";
  chat_session_id?: string | null;
  memory_version_used?: number | null;
  current_activity?: string | null;
  current_activity_kind?: "tool" | "thinking" | "assistant" | "room" | "idle" | null;
  current_activity_started_at?: string | null;
}

export interface LiveWorkerDetail extends LiveWorkerSummary {
  spec?: string;
  system_prompt?: string | null;
}

/**
 * Merge a lightweight summary or SSE state patch into an existing ``LiveWorkerDetail``
 * without clobbering detail-only fields (``spec``, ``system_prompt``) when omitted.
 */
export function mergeLiveWorkerDetail(
  prev: LiveWorkerDetail,
  patch: Partial<LiveWorkerDetail>,
): LiveWorkerDetail {
  return {
    ...prev,
    ...patch,
    spec: patch.spec !== undefined ? patch.spec : prev.spec,
    system_prompt:
      patch.system_prompt !== undefined ? patch.system_prompt : prev.system_prompt,
  };
}

export interface LiveWorkerEvent {
  seq: number;
  kind: LiveWorkerEventKind;
  text: string;
  created_at: string;
  metadata?: Record<string, unknown>;
}

export interface LiveWorkerRoomMessage {
  id: number;
  sender_seat: string;
  kind: string;
  body: string;
  created_at: string;
}

export interface LiveWorkerConsensusConcern {
  thread_id: number;
  message_id: number;
  from: string;
  to: string[];
  body_preview: string;
}

export interface LiveWorkerConsensus {
  ready: boolean;
  agreed_seats: string[];
  working_seats: string[];
  open_concerns: LiveWorkerConsensusConcern[];
}

export interface LiveWorkerListResult {
  task_id: string;
  coordinator_mode: LiveWorkerCoordinatorMode;
  coordinator_session_key: string | null;
  workers: LiveWorkerSummary[];
  consensus?: LiveWorkerConsensus;
  review_enabled?: boolean;
  global_review_enabled?: boolean;
  task_review_override?: boolean | null;
  /** True when the server does not expose `/api/v1/live_workers/*` yet. */
  unsupported?: boolean;
}

export type LiveWorkersListResponse = LiveWorkerListResult;

export interface SetLiveWorkerReviewRequest {
  enabled: boolean;
  task_id?: string;
  apply_globally?: boolean;
}

export interface SetLiveWorkerReviewResponse {
  task_id: string | null;
  review_enabled: boolean;
  global_review_enabled: boolean;
  task_review_override: boolean | null;
  reviewer_dispatch_id: string | null;
}

export interface LiveWorkerReadResult {
  worker: LiveWorkerDetail;
  events: LiveWorkerEvent[];
  room_messages: LiveWorkerRoomMessage[];
}

export interface StartLiveWorkerInput {
  name: string;
  role_kind?: LiveWorkerRoleKind;
  role_key?: string;
  role_charter?: string;
  spec: string;
  worktree_mode?: LiveWorkerWorktreeMode;
  owned_paths?: string[];
  profile_id?: string;
  keep_open?: boolean;
  reuse_existing?: boolean;
  fresh_session?: boolean;
}

export interface StartLiveWorkersRequest {
  task_id?: string;
  manager_id?: string;
  title?: string;
  project?: string;
  work_dir?: string;
  workers: StartLiveWorkerInput[];
}

export interface StartLiveWorkersResult {
  task_id: string;
  coordinator_session_key: string;
  workers: Array<LiveWorkerSummary & { reused?: boolean }>;
}

export interface SendLiveWorkerRequest {
  task_id: string;
  to: string;
  body: string;
  kind?: LiveWorkerSendKind;
  delivery?: LiveWorkerDeliveryMode;
  interrupt?: boolean;
  keep_open?: boolean;
}

export interface SendLiveWorkerResult {
  task_id: string;
  to: string;
  matched_dispatches: string[];
  delivery_mode: string;
  fallback_reason?: string | null;
  interrupt_status: LiveWorkerInterruptStatus;
  message_id: number | null;
}

export interface StopLiveWorkerRequest {
  task_id: string;
  dispatch_id?: string;
  action?: LiveWorkerStopAction;
}

export interface StopLiveWorkerResult {
  task_id: string;
  stopped: Array<{ dispatch_id: string; seat_key: string; state: string }>;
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

export function isActiveLiveWorkerState(state: LiveWorkerState): boolean {
  return state === "starting" || state === "working" || state === "idle";
}

export async function listLiveWorkers(
  taskId: string,
  signal?: AbortSignal,
): Promise<LiveWorkerListResult> {
  try {
    const res = unwrap(
      await callV1<LiveWorkerListResult>(
        "/api/v1/live_workers/list",
        { task_id: taskId },
        { signal },
      ),
    );
    return {
      task_id: res.task_id ?? taskId,
      coordinator_mode: res.coordinator_mode === "employee" ? "employee" : "planner",
      coordinator_session_key: res.coordinator_session_key ?? null,
      workers: Array.isArray(res.workers) ? res.workers : [],
      ...(res.consensus && typeof res.consensus === "object"
        ? {
            consensus: {
              ready: Boolean(res.consensus.ready),
              agreed_seats: Array.isArray(res.consensus.agreed_seats) ? res.consensus.agreed_seats : [],
              working_seats: Array.isArray(res.consensus.working_seats) ? res.consensus.working_seats : [],
              open_concerns: Array.isArray(res.consensus.open_concerns) ? res.consensus.open_concerns : [],
            },
          }
        : {}),
      review_enabled: typeof res.review_enabled === "boolean" ? res.review_enabled : false,
      global_review_enabled: typeof res.global_review_enabled === "boolean" ? res.global_review_enabled : false,
      task_review_override:
        typeof res.task_review_override === "boolean" ? res.task_review_override : null,
    };
  } catch (err) {
    if (isMissingOperation(err)) {
      return {
        task_id: taskId,
        coordinator_mode: "planner",
        coordinator_session_key: null,
        workers: [],
        review_enabled: false,
        global_review_enabled: false,
        task_review_override: null,
        unsupported: true,
      };
    }
    throw err;
  }
}

export async function readLiveWorker(
  dispatchId: string,
  options?: { limit?: number; signal?: AbortSignal },
): Promise<LiveWorkerReadResult | null> {
  try {
    const body: Record<string, unknown> = { dispatch_id: dispatchId };
    if (typeof options?.limit === "number") body.limit = options.limit;
    const res = unwrap(
      await callV1<LiveWorkerReadResult>(
        "/api/v1/live_workers/read",
        body,
        { signal: options?.signal },
      ),
    );
    const rawWorker = res.worker;
    const normalizedWorker: LiveWorkerDetail = {
      ...rawWorker,
      ...(rawWorker && "system_prompt" in rawWorker
        ? {
            system_prompt:
              typeof rawWorker.system_prompt === "string"
                ? rawWorker.system_prompt
                : null,
          }
        : {}),
    };
    return {
      worker: normalizedWorker,
      events: Array.isArray(res.events) ? res.events : [],
      room_messages: Array.isArray(res.room_messages) ? res.room_messages : [],
    };
  } catch (err) {
    if (isMissingOperation(err)) {
      return null;
    }
    throw err;
  }
}

export async function startLiveWorkers(
  input: StartLiveWorkersRequest,
  signal?: AbortSignal,
): Promise<StartLiveWorkersResult> {
  return unwrap(
    await callV1<StartLiveWorkersResult>(
      "/api/v1/live_workers/start",
      input,
      { signal },
    ),
  );
}

export async function sendToLiveWorker(
  input: SendLiveWorkerRequest,
  signal?: AbortSignal,
): Promise<SendLiveWorkerResult> {
  return unwrap(
    await callV1<SendLiveWorkerResult>(
      "/api/v1/live_workers/send",
      input,
      { signal },
    ),
  );
}

export async function stopLiveWorker(
  input: StopLiveWorkerRequest,
  signal?: AbortSignal,
): Promise<StopLiveWorkerResult> {
  return unwrap(
    await callV1<StopLiveWorkerResult>(
      "/api/v1/live_workers/stop",
      input,
      { signal },
    ),
  );
}

export async function setLiveWorkerReview(
  params: SetLiveWorkerReviewRequest,
  signal?: AbortSignal,
): Promise<SetLiveWorkerReviewResponse> {
  return unwrap(
    await callV1<SetLiveWorkerReviewResponse>(
      "/api/v1/live_workers/set_review",
      params,
      { signal },
    ),
  );
}

export type LiveWorkerActivityKind = "tool" | "thinking" | "assistant" | "room" | "idle" | null;

export interface FleetPulseSummary {
  working_sessions: number;
  active_workers: number;
  needs_you_sessions: number;
  waiting_gates: number;
}

export interface FleetPulseSession {
  bot_id: string;
  bot_name: string;
  session_key: string;
  chat_session_id: string;
  kind: string;
  title: string;
  project_id: string | null;
  project_name: string | null;
  runtime_state: "working" | "needs_you" | "idle";
  status: "working" | "needs_you" | "idle" | "archived";
  legacy_task_id: string | null;
  task_status: string | null;
  primary_work_dir: string | null;
  worktree_path: string | null;
  waiting_gates: number;
  active_worker_count: number;
  total_worker_count: number;
  last_active_at: string | null;
}

export interface FleetPulseWorker {
  dispatch_id: string;
  task_id: string | null;
  manager_id: string;
  bot_name: string;
  coordinator_session_key: string | null;
  chat_session_id: string | null;
  seat_key: string;
  role_kind: LiveWorkerRoleKind;
  role_key: string;
  title: string;
  state: LiveWorkerState;
  work_dir: string;
  worktree_mode: LiveWorkerWorktreeMode;
  project_id: string | null;
  parent_dispatch_id: string | null;
  tree_depth: number;
  current_activity: string | null;
  current_activity_kind: LiveWorkerActivityKind;
  current_activity_started_at: string | null;
  updated_at: string | null;
}

export interface FleetPulseResponse {
  server_time: string;
  summary: FleetPulseSummary;
  active_sessions: FleetPulseSession[];
  active_workers: FleetPulseWorker[];
}

export async function fetchFleetPulse(
  params: { limit?: number; bot_id?: string; project_id?: string } = {},
  signal?: AbortSignal,
): Promise<FleetPulseResponse | null> {
  try {
    const res = unwrap(
      await callV1<FleetPulseResponse>("/api/v1/fleet/pulse", params, { signal }),
    );
    if (!res || typeof res !== "object" || !res.summary) return null;
    return {
      server_time: typeof res.server_time === "string" ? res.server_time : new Date().toISOString(),
      summary: {
        working_sessions: Number(res.summary.working_sessions) || 0,
        active_workers: Number(res.summary.active_workers) || 0,
        needs_you_sessions: Number(res.summary.needs_you_sessions) || 0,
        waiting_gates: Number(res.summary.waiting_gates) || 0,
      },
      active_sessions: Array.isArray(res.active_sessions) ? res.active_sessions : [],
      active_workers: Array.isArray(res.active_workers) ? res.active_workers : [],
    };
  } catch (err) {
    if (isMissingOperation(err) || (err instanceof V1Error && err.status === 404)) {
      return null;
    }
    return null;
  }
}
